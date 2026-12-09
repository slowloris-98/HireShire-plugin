"""Resume tuning: pick master entries and bullets per shortlisted job, render a PDF.

Sits between `orchestrate._collect_results` and `_track_results` when
`matcher.tune_resume` is on. One LLM call per job decides *which* entries and
bullets to use and which skills to list; bullet text is copied from the master,
never generated. A job whose picks and skills an earlier PDF already covers reuses
that PDF. Any failure passes the job through untailored — tuning never decides
whether a job is applied to.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from pathlib import Path

from pydantic import BaseModel

from hireshire import paths
from hireshire.matcher.config import MatcherSettings, load_matcher_config
from hireshire.tuner.master import Master, SkillRow, load_master
from hireshire.tuner.render import Picks, render

logger = logging.getLogger(__name__)


class PickedEntry(BaseModel):
    entry_id: str
    bullet_ids: list[str]


class Selection(BaseModel):
    # Field order is answer order: focus and skills are decided before any pick.
    job_focus: str
    job_skills: list[str]
    work: list[PickedEntry]
    projects: list[PickedEntry]
    skills_rows: list[SkillRow]


SYSTEM_PROMPT = """\
You tailor a resume to one job posting by SELECTING from the candidate's master \
resume. You never write, rephrase or invent experience.

Return:
- job_focus: 2-3 sentences on what the hiring manager really needs: the core \
problem this hire solves, the seniority, and the must-have skills. Make every pick \
below serve it.
- job_skills: the concrete skills, tools, languages, frameworks and platforms the \
posting asks for, as short names.
- work: EVERY work entry's id, each with the ids of its 3-6 bullets most relevant \
to this job.
- projects: at most {max_projects} project entries, most relevant first, each with \
the ids of its 2-4 most relevant bullets.
- skills_rows: at most 4 rows (label + items) for the resume's skills section. \
List only skills the master resume shows evidence of, the ones this job asks for \
first, using the posting's spelling where it names the same thing. Include every \
job skill the master shows ANYWHERE, even in entries you did not select. Never add \
a skill the master resume does not show.

Use only ids that appear in the master resume."""


def tuner_settings() -> MatcherSettings | None:
    """The matcher settings when tuning is on and the master file exists, else None."""
    s = load_matcher_config().settings
    if s.tune_resume and s.master_path and not s.skip_llm \
            and paths.resolve_data(s.master_path).exists():
        return s
    return None


def _make_backend(settings: MatcherSettings):
    from hireshire.matcher.scorer import ClaudeCodeBackend, CodexBackend

    settings = tune_backend_settings(settings)
    provider = (settings.provider or os.environ.get("LLM_PROVIDER", "claude_code")).lower()
    cls = {"claude_code": ClaudeCodeBackend, "codex": CodexBackend}.get(provider)
    if cls is None:
        raise ValueError(f"resume tuning needs the claude_code or codex provider, not {provider!r}")
    return cls(settings, asyncio.Semaphore(1), schema=Selection)


def tune_backend_settings(settings: MatcherSettings) -> MatcherSettings:
    """The judge's settings with the tuner's own provider/model, where set."""
    update = {k: v for k, v in (("provider", settings.tune_provider),
                                ("model", settings.tune_model)) if v}
    return settings.model_copy(update=update)


def _prompt(record: dict, master: Master, max_chars: int) -> str:
    pool = {
        "entries": [e.model_dump(include={"id", "kind", "title", "org", "tech", "bullets"})
                    for e in master.entries],
        "skills": [r.model_dump() for r in master.skills],
    }
    return (
        f"Job: {record.get('title', '')} at {record.get('company', '')}\n\n"
        f"<job_description>\n{(record.get('description') or '')[:max_chars]}\n</job_description>\n\n"
        f"<master_resume>\n{json.dumps(pool, ensure_ascii=False)}\n</master_resume>"
    )


def _evidenced(skill: str, corpus: str) -> bool:
    s = skill.strip()
    return bool(s) and re.search(rf"(?<!\w){re.escape(s)}(?!\w)", corpus, re.I) is not None


def picks_from(master: Master, sel: Selection, max_projects: int) -> Picks:
    """Validated picks: known ids only, bullets in master order, every work entry kept."""
    def take(p: PickedEntry, kind: str):
        e = master.entry(p.entry_id)
        if e is None or e.kind != kind:
            return None
        ids = set(p.bullet_ids)
        return e, [b for b in e.bullets if b.id in ids]

    work = {t[0].id: t[1] for t in (take(p, "work") for p in sel.work) if t}
    picks: Picks = [(e, work.get(e.id) or e.bullets[:3]) for e in master.entries if e.kind == "work"]
    seen: set[str] = set()
    for p in sel.projects:
        t = take(p, "project")
        if t and t[1] and t[0].id not in seen and len(seen) < max_projects:
            seen.add(t[0].id)
            picks.append(t)
    return picks


def skills_from(rows: list[SkillRow], corpus: str) -> list[SkillRow]:
    """The model's skills rows with every item the master does not evidence dropped."""
    out = []
    for r in rows[:4]:
        items = list(dict.fromkeys(i.strip() for i in r.items if _evidenced(i, corpus)))
        if items and r.label.strip():
            out.append(SkillRow(label=r.label.strip(), items=items))
    return out


def skills_for(sel: Selection, corpus: str) -> list[SkillRow]:
    """`skills_from`, plus every job skill the master evidences anywhere (even in an
    entry not picked) that the model left out, placed first."""
    rows = skills_from(sel.skills_rows, corpus)
    listed = {i.lower() for r in rows for i in r.items}
    missing = list(dict.fromkeys(s.strip() for s in sel.job_skills
                                 if _evidenced(s, corpus) and s.strip().lower() not in listed))
    if not missing:
        return rows
    if not rows:
        return [SkillRow(label="Skills", items=missing)]
    return [SkillRow(label=rows[0].label, items=missing + rows[0].items), *rows[1:]]


def content_key(master: Master, picks: Picks) -> str:
    """Same key ⇔ same rendered entries and bullet text (skills compared separately)."""
    blob = json.dumps([
        master.model_dump(exclude={"entries", "skills"}),
        [[e.model_dump(exclude={"bullets"}), [b.text for b in bs]] for e, bs in picks],
    ], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _filename(record: dict) -> str:
    parts = (re.sub(r"[^\w-]+", "-", str(record.get(k) or "")).strip("-")[:40]
             for k in ("company", "title", "job_id"))
    return "_".join(p for p in parts if p) + ".pdf"


def _reusable(db, key: str, need: set[str]) -> tuple[str, str] | None:
    for path, skills_json in db.find_tuned(key):
        have = {i.lower() for i in json.loads(skills_json or "[]")}
        if need <= have and Path(path).exists():
            return path, skills_json
    return None


async def tune_one(record: dict, master: Master, backend, settings: MatcherSettings, db) -> str:
    """Tailor (or reuse) a resume for one job, record it on the posting, return its path."""
    sel = await backend.call(_prompt(record, master, settings.max_content_chars),
                             SYSTEM_PROMPT.format(max_projects=settings.tune_max_projects))
    picks = picks_from(master, sel, settings.tune_max_projects)
    if not any(bs for _, bs in picks):
        raise ValueError("the selection named no known bullets")
    corpus = master.to_text()
    skills = skills_for(sel, corpus) or master.skills
    key = content_key(master, picks)
    need = {s.strip().lower() for s in sel.job_skills if _evidenced(s, corpus)}

    hit = await asyncio.to_thread(_reusable, db, key, need)
    if hit:
        path, skills_json = hit
    else:
        out = paths.tailored_dir() / _filename(record)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(await asyncio.to_thread(render, master, picks, skills))
        path, skills_json = str(out), json.dumps([i for r in skills for i in r.items])
    await asyncio.to_thread(db.record_tuned, record["job_id"], record["company"],
                            path, key, skills_json)
    logger.info("Resume %s for %s — %s: %s (focus: %s)", "reused" if hit else "tailored",
                record["company"], record.get("title", ""), path, sel.job_focus)
    return path


async def run_tuner(in_q: asyncio.Queue, out_q: asyncio.Queue, settings: MatcherSettings) -> None:
    """Forward every record, adding `resume_pdf` when tailoring worked."""
    from hireshire.storage.db import get_db

    try:
        master = load_master(paths.resolve_data(settings.master_path))
        backend = _make_backend(settings)
    except Exception:  # noqa: BLE001 - tuning is optional; the sweep goes on untailored
        logger.exception("Resume tuner could not start — using the original resume this sweep")
        master = backend = None
    db = get_db()
    try:
        while (record := await in_q.get()) is not None:
            if backend is not None:
                try:
                    record["resume_pdf"] = await tune_one(record, master, backend, settings, db)
                except Exception as exc:  # noqa: BLE001 - one job's failure is not the sweep's
                    logger.warning("Resume tuning failed for %s — %s; using the original: %s",
                                   record.get("company"), record.get("title"), exc)
            await out_q.put(record)
    finally:
        await out_q.put(None)
