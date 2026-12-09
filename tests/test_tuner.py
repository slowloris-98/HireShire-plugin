"""Resume tuner: picks come from the master verbatim, skills need evidence, and a
selection an earlier PDF already covers reuses it."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from hireshire import tuner
from hireshire.matcher.config import MatcherSettings
from hireshire.models.job import Job, Location
from hireshire.storage.db import Database
from hireshire.tuner.master import Master, SkillRow

MASTER = {
    "name": "Ada Lovelace",
    "contact": [{"text": "ada@example.com", "url": "mailto:ada@example.com"}],
    "entries": [
        {"id": "acme", "kind": "work", "title": "Engineer", "org": "Acme", "dates": "2020 – 2024",
         "bullets": [{"id": f"w{i}", "text": f"Built **thing {i}** with Python and AWS."}
                     for i in range(1, 6)]},
        *({"id": f"p{n}", "kind": "project", "title": f"Project {n}", "tech": "Docker",
           "bullets": [{"id": f"p{n}b{i}", "text": f"Project {n} bullet {i}."} for i in range(1, 4)]}
          for n in range(1, 5)),
    ],
    "skills": [{"label": "Languages", "items": ["Python", "SQL"]},
               {"label": "Cloud", "items": ["AWS", "Docker"]}],
}


def _master() -> Master:
    return Master.model_validate(MASTER)


def _sel(**over) -> tuner.Selection:
    base = dict(
        job_focus="Ship Python services on AWS.",
        work=[{"entry_id": "acme", "bullet_ids": ["w3", "w1", "nope"]}],
        projects=[{"entry_id": "p2", "bullet_ids": ["p2b1"]},
                  {"entry_id": "acme", "bullet_ids": ["w1"]},       # wrong kind
                  {"entry_id": "ghost", "bullet_ids": ["x"]},       # unknown
                  {"entry_id": "p1", "bullet_ids": ["p1b2", "p1b3"]}],
        job_skills=["Python", "Kubernetes"],
        skills_rows=[{"label": "Languages", "items": ["Python", "Rust"]},
                     {"label": "Cloud", "items": ["AWS", "Docker"]}],
    )
    base.update(over)
    return tuner.Selection.model_validate(base)


def test_picks_keep_known_ids_in_master_order_and_never_invent_text():
    m = _master()
    picks = tuner.picks_from(m, _sel(), max_projects=3)
    assert [(e.id, [b.id for b in bs]) for e, bs in picks] == [
        ("acme", ["w1", "w3"]), ("p2", ["p2b1"]), ("p1", ["p1b2", "p1b3"])]
    texts = {b.text for e in m.entries for b in e.bullets}
    assert all(b.text in texts for _, bs in picks for b in bs)


def test_projects_are_capped_and_a_skipped_work_entry_keeps_its_first_bullets():
    picks = tuner.picks_from(_master(), _sel(work=[]), max_projects=1)
    assert [(e.id, len(bs)) for e, bs in picks] == [("acme", 3), ("p2", 1)]


def test_skills_without_evidence_in_the_master_are_dropped():
    rows = tuner.skills_from(_sel().skills_rows, _master().to_text())
    assert rows == [SkillRow(label="Languages", items=["Python"]),
                    SkillRow(label="Cloud", items=["AWS", "Docker"])]


class _Backend:
    def __init__(self, sel):
        self.sel, self.calls = sel, 0

    async def call(self, prompt, system_prompt):
        self.calls += 1
        assert "<master_resume>" in prompt and "never write" in system_prompt
        return self.sel


def _posting(job_id: str) -> Job:
    now = datetime.now(timezone.utc)
    return Job(source="greenhouse", board_token="acme", job_id=job_id, title="Engineer",
               location=Location(name="Remote"),
               absolute_url=f"https://example.com/{job_id}",  # type: ignore[arg-type]
               updated_at=now, scraped_at=now, content_text="Python AWS")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(tuner.paths, "tailored_dir", lambda: tmp_path / "tailored")
    db = Database(tmp_path / "t.db")
    db.insert_jobs("2026-12-08T00-00-00Z", [_posting(j) for j in ("j1", "j2", "j3")])
    return db


def _tune(db, backend, job_id):
    rec = {"job_id": job_id, "company": "acme", "title": "Engineer", "description": "Python AWS"}
    return asyncio.run(tuner.tune_one(rec, _master(), backend, MatcherSettings(), db))


def test_same_selection_reuses_the_pdf_and_new_skills_force_a_new_one(env):
    first = _tune(env, _Backend(_sel()), "j1")
    assert first.endswith(".pdf") and open(first, "rb").read(4) == b"%PDF"
    assert _tune(env, _Backend(_sel()), "j2") == first, "same picks, skills covered"

    wider = _sel(job_skills=["SQL"],
                 skills_rows=[{"label": "Languages", "items": ["Python", "SQL"]}])
    assert _tune(env, _Backend(wider), "j3") != first, "SQL is not on the first PDF"
    row = env._conn.execute(
        "SELECT tuned_resume_path, tune_skills FROM postings WHERE job_id = 'j3'").fetchone()
    assert "SQL" in json.loads(row[1])


def test_a_failed_selection_passes_the_job_through_untailored(env, tmp_path, monkeypatch):
    class Boom:
        async def call(self, *a):
            raise RuntimeError("cli died")

    monkeypatch.setattr(tuner, "_make_backend", lambda s: Boom())
    monkeypatch.setattr("hireshire.storage.db.get_db", lambda *a, **k: env)
    (tmp_path / "m.json").write_text(json.dumps(MASTER), encoding="utf-8")

    async def go():
        q_in, q_out = asyncio.Queue(), asyncio.Queue()
        await q_in.put({"job_id": "j1", "company": "acme", "title": "Engineer"})
        await q_in.put(None)
        await tuner.run_tuner(q_in, q_out, MatcherSettings(master_path=str(tmp_path / "m.json")))
        return [await q_out.get(), await q_out.get()]

    rec, sentinel = asyncio.run(go())
    assert "resume_pdf" not in rec and rec["job_id"] == "j1" and sentinel is None


def test_a_needed_skill_from_an_unselected_project_still_reaches_the_skills_section():
    m = _master()
    m.entries[-1].tech = "Docker, Terraform"          # p4, never picked below
    sel = _sel(job_skills=["Terraform", "Kubernetes"],
               projects=[{"entry_id": "p1", "bullet_ids": ["p1b1"]}])
    rows = tuner.skills_for(sel, m.to_text())
    assert rows[0].items[0] == "Terraform"
    assert "Kubernetes" not in {i for r in rows for i in r.items}


def test_the_tuner_backend_overrides_only_what_is_set():
    s = MatcherSettings(provider="claude_code", model="sonnet",
                        tune_provider="codex", tune_model="gpt-5-mini")
    t = tuner.tune_backend_settings(s)
    assert (t.provider, t.model, t.effort) == ("codex", "gpt-5-mini", s.effort)
    assert (s.provider, s.model) == ("claude_code", "sonnet")
    same = tuner.tune_backend_settings(MatcherSettings(provider="codex", model="gpt-x"))
    assert (same.provider, same.model) == ("codex", "gpt-x")
