"""End-to-end matcher run with LLM scoring disabled.

This is the path `orchestrate.py --no-llm` takes, and the one to use for testing a
fresh install without spending scoring quota. It is worth a real test because it is
easy to leave behind: every code path that emits results has to be implemented
twice, once for the scorer and once for the passthrough, and the passthrough is the
one nobody runs day to day.

The regression it guards specifically: cluster siblings are deliberately absent
from `_spend_budget`'s `dropped` list, because normally the scorer emits them. A
passthrough that forgot to do the same would drop them on the floor — no database
row, no export, never marked seen.

No network, no model weights, no LLM: the funnel is off (so torch is never
imported) and the reranker is a no-op without a search profile.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

import matcher as matcher_mod
from hireshire.matcher.config import MatcherConfig
from hireshire.models.job import Job
from hireshire.storage.db import Database

RUN_ID = "2026-08-14T00-00-00Z"
OLDER_RUN_ID = "2026-08-13T00-00-00Z"


def make_job(
    job_id: str, title: str, board: str = "acme", content_text: str | None = None
) -> Job:
    now = datetime.now(timezone.utc)
    return Job(
        source="greenhouse",
        board_token=board,
        job_id=job_id,
        title=title,
        location={"name": f"City {job_id}"},
        absolute_url=f"https://example.com/{job_id}",
        updated_at=now,
        # Distinct by default, by a margin wider than `max_word_diff` — clustering
        # keys on the description, so a shared constant (or a near-identical one)
        # would collapse every job in a test into a single cluster.
        content_text=(
            content_text if content_text is not None
            else " ".join(f"unique-{job_id}-token-{i}" for i in range(12))
        ),
        scraped_at=now,
    )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    db = Database(tmp_path / "test.db")

    cfg = MatcherConfig.model_validate({
        "settings": {
            "threshold": 85,
            "skip_llm": True,
            "resume_path": str(tmp_path / "resume.pdf"),
        },
        # Funnel off keeps torch out of the test entirely; top_k and dedupe are read
        # from this block regardless, which is what we are exercising.
        "funnel": {"enabled": False, "top_k": 3},
    })

    monkeypatch.setattr(matcher_mod, "load_matcher_config", lambda: cfg)
    monkeypatch.setattr(matcher_mod, "get_db", lambda *a, **k: db)
    monkeypatch.setattr(matcher_mod, "load_candidate_text", lambda *a, **k: "resume text")
    # No profile -> Reranker.usable is False -> every score is 0.0 and no model
    # is ever loaded.
    monkeypatch.setattr(matcher_mod, "_load_search_profile", lambda settings: "")
    return db


def run_queue_mode(jobs, db=None):
    """Drive matcher.main the way orchestrate does: one company batch, then the
    sentinel.

    Including the scrape, which the real pipeline does first: `RunStore.save_company`
    writes the postings and *then* queues the batch, and `upsert_match` is an UPDATE
    onto those rows. A harness that only queued would have the matcher write its
    verdicts onto nothing.
    """
    async def go():
        if db is not None and not db.get_jobs([j.job_id for j in jobs]):
            db.insert_jobs(RUN_ID, jobs)
        in_q: asyncio.Queue = asyncio.Queue()
        out_q: asyncio.Queue = asyncio.Queue()
        await in_q.put(("acme", jobs))
        await in_q.put(None)
        await matcher_mod.main(
            in_queue=in_q, out_queue=out_q, quiet=True, run_id=RUN_ID, skip_llm=True
        )
        forwarded = []
        while True:
            item = await out_q.get()
            if item is None:
                break
            forwarded.append(item)
        return forwarded

    return asyncio.run(go())


def test_a_job_is_checked_again_once_its_description_appears(harness):
    job = make_job("j1", "Account Manager")
    empty = job.model_copy(update={"content_text": None})

    assert run_queue_mode([empty], db=harness) == []
    assert ("acme", "j1") not in harness.seen_ids()

    assert [j.job_id for _, j in run_queue_mode([job], db=harness)] == ["j1"]


def test_results_are_emitted_before_the_sweep_finishes(harness):
    """The streaming claim, and the only test that can catch it regressing.

    The matcher used to pool every candidate until the scraper's sentinel arrived,
    because top-K was a decision across the whole sweep. With selection now a
    per-job cutoff, an employer's batch is judged the moment it lands — so results
    must appear on `out_queue` while later batches are still being scraped.

    The harness feeds one batch, waits, and asserts something has already come out
    *before* the sentinel goes in. Under the old design this hangs at the `get()`,
    because nothing is emitted until the run ends.
    """
    async def go():
        in_q: asyncio.Queue = asyncio.Queue()
        out_q: asyncio.Queue = asyncio.Queue()
        await in_q.put(("acme", [make_job("j1", "Account Manager")]))

        task = asyncio.create_task(matcher_mod.main(
            in_queue=in_q, out_queue=out_q, quiet=True, run_id=RUN_ID, skip_llm=True,
        ))
        # No sentinel yet: the scraper is still working. A result here means the
        # first batch was processed on arrival rather than queued for the end.
        early = await asyncio.wait_for(out_q.get(), timeout=5)

        await in_q.put(None)
        await asyncio.wait_for(task, timeout=5)
        return early

    result, job = asyncio.run(go())
    assert job.job_id == "j1"
    assert result.job_id == "j1"


# Long enough to be compared: descriptions of 20 words or fewer are never clustered.
REQUISITION = " ".join(f"duty{i}" for i in range(40))


def test_no_llm_run_emits_every_job_including_cluster_siblings(harness):
    db = harness
    jobs = [
        make_job("d1", "Multi-Media Account Executive", content_text=REQUISITION),
        make_job("d2", "Multi-Media Account Executive", content_text=REQUISITION),
        # Same requisition, different title — the title is not consulted.
        make_job("d3", "Multi-Media Account Executive - 101.5", content_text=REQUISITION),
        make_job("solo", "Client Success Manager"),
    ]
    forwarded = run_queue_mode(jobs, db)

    rows = {r["job_id"]: r for r in db.load_all_matches(RUN_ID)}
    # The regression: all four jobs must have a row. Three of them are one cluster,
    # and the two siblings are emitted by the passthrough, not by _spend_budget.
    assert set(rows) == {"d1", "d2", "d3", "solo"}, "a sibling was dropped on the floor"

    siblings = [r for r in rows.values() if r.get("cluster_representative")]
    assert len(siblings) == 2
    for s in siblings:
        assert s["cluster_size"] == 3
        # Each keeps its own identity, so the user can still apply per location.
        assert s["absolute_url"].endswith(s["job_id"])

    # Only the representative reaches the apply queue: three copies of one
    # requisition must not become three applications.
    assert len(forwarded) == 2, "one queued row per cluster"
    queued = {r.job_id for r, _ in forwarded}
    assert "solo" in queued
    # Which of the three copies represents the cluster is not pinned: without a
    # search profile every rerank score is 0.0, so the tie falls to `updated_at`,
    # which is identical across the fixture. Exactly one of them must be queued.
    assert len(queued & {"d1", "d2", "d3"}) == 1
    for r, _ in forwarded:
        assert r.cluster_representative is None, "a sibling reached the apply queue"


def test_no_llm_run_makes_no_scoring_calls(harness, monkeypatch):
    """The whole point: nothing may reach a backend."""
    def explode(*a, **k):
        raise AssertionError("skip_llm must not construct an LLM backend")

    monkeypatch.setattr(matcher_mod, "make_backend", explode)
    run_queue_mode([make_job("j1", "Account Manager")], harness)
    assert len(harness.load_all_matches(RUN_ID)) == 1


def test_passthrough_rows_are_shortlisted_despite_a_high_threshold(harness):
    """skip_llm means "no verdict", and `is_shortlisted` treats an absent score as
    passing. With threshold 85 — which nothing ever reached — this is what makes a
    --no-llm run produce a non-empty shortlist to exercise the rest of the pipeline.
    """
    run_queue_mode([make_job("j1", "Account Manager")], harness)
    rows = harness.load_all_matches(RUN_ID)
    assert rows[0]["relevance_score"] is None
    assert rows[0]["shortlisted"] is True


def test_the_matcher_bar_counts_this_sweeps_own_work(harness):
    """The overview's matcher bar divides by what this sweep had work to do on, so its
    numerator counts `unseen` rather than the whole batch.

    Its numerator still has to count jobs that never get a `matches` row — a title-gate
    rejection is work this sweep did — but **not** one the seen-store skips because an
    earlier sweep judged it. That posting still carries this sweep in `last_run_id`,
    since the scraper upserts every posting it finds, and `_new_work_sql` leaves it out
    of the denominator because its `first_run_id` and `scored_run_id` both name the
    earlier sweep. The two halves are defined against each other: counting the whole
    batch against a first-sighting denominator reads a clamped 100% from the first
    batch of every repeat sweep.
    """
    db = harness
    db.start_progress(RUN_ID, apply_enabled=False)
    # What the scraper leaves behind: `old` was found by an earlier sweep and found
    # again by this one, `j1` only by this one.
    db.insert_jobs(OLDER_RUN_ID, [make_job("old", "Account Manager")])
    db.insert_jobs(RUN_ID, [make_job("j1", "Account Manager"),
                            make_job("old", "Account Manager")])
    # Retired *after* the scrape, deliberately: `mark_seen` is an UPDATE onto the
    # posting, so retiring an id nothing has scraped yet records nothing at all.
    db.mark_seen([("acme", "old")])
    run_queue_mode([make_job("j1", "Account Manager"),
                    make_job("old", "Account Manager")], db)

    assert len(db.load_all_matches(RUN_ID)) == 1
    progress = db.run_progress(RUN_ID)
    assert progress["jobs_processed"] == 1
    # And the bar reads done rather than clamped: numerator and denominator agree.
    assert progress["jobs_in_scope"] == 1


def test_the_call_cap_still_bounds_a_no_llm_run(harness):
    """top_k is 3 in the fixture, and clusters — not postings — are what it counts.

    The cap applies even with `skip_llm`, where no call is made at all. That is
    deliberate: a --no-llm run exists to exercise the pipeline, and it should exercise
    the same selection the real one would rather than a more permissive path.
    """
    jobs = [make_job(f"j{i}", f"Account Manager {i}") for i in range(6)]
    run_queue_mode(jobs, harness)

    rows = harness.load_all_matches(RUN_ID)
    dropped = [r for r in rows if r.get("skip_reason") == matcher_mod.CAP_SKIP_REASON]
    passed = [r for r in rows if r.get("skip_reason") == "llm_skipped"]
    assert len(passed) == 3
    assert len(dropped) == 3


# --- judging several employers at once --------------------------------------------

class _FakeScorer:
    """Stands in for `JobScorer`: records how many verdicts were in flight at once."""
    last_error = "boom"
    last_error_was_launch = False
    usage = None

    def __init__(self, fail: bool = False):
        self.fail, self.calls, self.active, self.peak = fail, 0, 0, 0

    async def score(self, job, resume_text, run_id, projects_text=""):
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        return matcher_mod.MatchResult(
            job_id=job.job_id, board_token=job.board_token, title=job.title,
            location=job.location.name, absolute_url=str(job.absolute_url),
            relevance_score=0 if self.fail else 90, match_reasons=[], disqualifiers=[],
            recommend=not self.fail, skipped=self.fail,
            skip_reason="api_error" if self.fail else None,
            scored_at=datetime.now(timezone.utc), source_run_id=run_id,
        )


def judge_employers(db, monkeypatch, scorer, count: int):
    """One job from each of `count` employers, judged by `scorer`, two at a time."""
    cfg = matcher_mod.load_matcher_config()
    cfg.settings.skip_llm = False
    cfg.settings.concurrency = 2
    cfg.funnel.top_k = 0
    monkeypatch.setattr(matcher_mod, "make_backend", lambda *a: None)
    monkeypatch.setattr(matcher_mod, "JobScorer", lambda **k: scorer)
    # The harness has no search profile, so no role score; keep the fake's own.
    monkeypatch.setattr(matcher_mod, "_apply_role_match", lambda *a: None)
    jobs = [make_job(f"j{i}", "Account Manager", board=f"co{i}") for i in range(count)]
    db.start_progress(RUN_ID, apply_enabled=False)
    db.insert_jobs(RUN_ID, jobs)

    async def go():
        in_q, out_q = asyncio.Queue(), asyncio.Queue()
        for job in jobs:
            in_q.put_nowait((job.board_token, [job]))
        in_q.put_nowait(None)
        await matcher_mod.main(in_queue=in_q, out_queue=out_q, quiet=True, run_id=RUN_ID)
        return [out_q.get_nowait() for _ in range(out_q.qsize())]

    return asyncio.run(go())


def test_employers_are_judged_side_by_side_within_the_limit(harness, monkeypatch):
    scorer = _FakeScorer()
    out = judge_employers(harness, monkeypatch, scorer, 6)

    assert scorer.peak == 2
    assert out[-1] is None and out.count(None) == 1  # nothing after the sentinel
    assert {job.job_id for _, job in out[:-1]} == {f"j{i}" for i in range(6)}
    assert len(harness.load_all_matches(RUN_ID)) == 6
    assert harness.run_progress(RUN_ID)["jobs_processed"] == 6


def test_a_broken_backend_stops_with_every_employer_already_queued(harness, monkeypatch):
    """The breaker has to be read just before each call. Read when the employer was
    queued, all 20 would have passed it before the first failure came back."""
    scorer = _FakeScorer(fail=True)
    assert judge_employers(harness, monkeypatch, scorer, 20) == [None]
    assert scorer.calls <= matcher_mod._BREAKER_LIMIT + 1
    assert harness.seen_ids() == set()  # all of them come back next sweep


def test_one_employers_failure_does_not_lose_the_others(harness, monkeypatch):
    append = matcher_mod.MatchStore.append_result

    async def flaky(self, result):
        if result.job_id == "j1":
            raise OSError("disk hiccup")
        await append(self, result)

    monkeypatch.setattr(matcher_mod.MatchStore, "append_result", flaky)
    out = judge_employers(harness, monkeypatch, _FakeScorer(), 4)

    assert out[-1] is None
    assert {job.job_id for _, job in out[:-1]} == {"j0", "j2", "j3"}
    assert ("co1", "j1") not in harness.seen_ids()
