"""Every database read the overview page needs, in one place.

Kept separate from the renderer so that the expensive question — "how much does
it cost to refresh this page?" — has a single answer. The page is rebuilt
repeatedly *during* a sweep, so the shape here matters:

* `run_snapshot` is all counts. It stays cheap for the whole run.
* `overview_snapshot` loads rows, and the rows are real work for most of a sweep —
  `matches` fills from the first employer on, because selection is a streaming
  per-job cutoff rather than a global top-K resolved at the sentinel. It therefore
  takes the caller's already-loaded `run` and `records` rather than re-deriving
  them, and `reporting.refresh` passes both. Do not assume an early call is free:
  that was true only under top-K, and `reporting/__init__.py` documents the same
  correction for the same reason.

Nothing here imports the matcher or funnel config modules. Those pull in pydantic
and the phase loaders, and this runs on the pipeline's progress callbacks; the two
settings the reports actually want are read straight out of the YAML, exactly as
`paths.workspace_dir()` does and for the same reason.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import yaml

from hireshire import paths, run_ids as run_id_utils
from hireshire.applier import limits
from hireshire.storage.db import (DECLINED_BY_USER, PHASE_MATCH, PHASE_PIPELINE,
                                 PHASE_SCRAPE, Database)

logger = logging.getLogger(__name__)

# How `relevance_score` is built, from hireshire/matcher/scorer.py. The first two add up
# to it. The three categories carry points only on rows judged before the checklist was
# scored in code; on newer rows they show their rationale alone.
RUBRIC = (
    ("requirements_score", None, "Requirements met", 60),
    ("role_match_score", None, "Role match", 40),
    ("core_skills_score", "core_skills_rationale", "Core skills", 40),
    ("experience_score", "experience_rationale", "Relevant experience", 40),
    ("education_bonus_score", "education_rationale", "Education & nice-to-haves", 20),
)

# Skip reasons that mean "judged, just not by its own LLM call" or "judged and
# lost", as opposed to "the scorer broke". Only the first group is worth naming in
# a report; the rest are surfaced verbatim.
REASON_LABELS = {
    "": "Scored by the LLM",
    "rerank_below_cutoff": "Below the relevance cutoff — the cross-encoder read it and said no",
    "llm_call_cap_reached": "Reached the run's call cap — still eligible next sweep",
    "yoe_below_requirement": "Asks for more years of experience than the resume shows",
    # Written by runs made before selection became a cutoff. Nothing produces it any
    # more, but the reports render historical rows and an unlabelled reason shows up
    # verbatim, which reads as a bug.
    "rerank_below_top_k": "Over budget — lost the top-K race",
    "duplicate_of_cluster": "Duplicate requisition — verdict copied from its cluster",
    # Written by the applier, not the matcher: the posting page stated a location
    # outside `scraper.location_filter`. The job keeps its LLM score — it was judged,
    # then found to be somewhere the user will not work.
    "location_mismatch": "Outside your search locations",
    # Written by the user, not the engine: they read the posting and decided against it.
    # Keyed off the constant rather than the literal so the writer and the label cannot
    # drift apart. Same shape as `location_mismatch` — judged, then retired on a verdict
    # reached afterwards, so the row keeps its LLM score.
    DECLINED_BY_USER: "You decided not to pursue this one",
    "no_content_text": "No description text to score",
    "posted_too_old": "Posted before your age window — its date came with the description",
    "api_error": "Scoring call failed",
}


def _matcher_settings() -> dict[str, Any]:
    """`threshold` and `top_k`, read directly from the user's YAML.

    Never raises: a report that cannot find the threshold still renders, it just
    stops claiming to know where the cutoff was.
    """
    out: dict[str, Any] = {"threshold": None, "top_k": None}
    try:
        raw = yaml.safe_load(
            paths.config_file("matcher.yaml").read_text(encoding="utf-8")
        ) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.debug("Could not read matcher.yaml for the report: %s", exc)
        return out
    out["threshold"] = (raw.get("settings") or {}).get("threshold")
    out["top_k"] = (raw.get("funnel") or {}).get("top_k")
    return out


def _company_limit() -> SimpleNamespace | None:
    """The per-company cap as the worker will apply it, or `None` when nothing holds.

    Read straight out of `applier.yaml` for the reason the module docstring gives, with
    the worker's own defaults behind it. `None` when the applier is off — a job nothing
    will apply to is not being held — or when the cap is. Never raises.
    """
    try:
        raw = yaml.safe_load(
            paths.config_file("applier.yaml").read_text(encoding="utf-8")
        ) or {}
        s = raw.get("settings") or {}
        limit = SimpleNamespace(
            max_per_company=int(s.get("max_per_company", limits.DEFAULT_MAX_PER_COMPANY)),
            company_window_hours=int(s.get("company_window_hours", limits.DEFAULT_WINDOW_H)),
        )
    except (OSError, yaml.YAMLError, TypeError, ValueError, AttributeError) as exc:
        logger.debug("Could not read applier.yaml for the report: %s", exc)
        return None
    if s.get("enable_applier") is not True or not limits.enabled(limit):
        return None
    return limit


def mark_holds(db: Database, rows: list[dict], limit: SimpleNamespace | None,
               now: datetime | None = None) -> list[dict]:
    """Copies of `rows` with `hold_until`/`hold_count` on those the cap will hold.

    The same rule on the same table the worker reads before each launch, so the
    shortlisted section's `Company limit reached` line says exactly what the next sweep
    will do. Computed at render and never stored: a stored marker would have to be
    cleared when the slot frees, and a missed clear would leave the label lying.

    Relative to *now*, not to the page's scope: a day page for a past day would compute
    its holds from today's submissions. It never does in practice, because `refresh` is
    only ever driven by a live run and `jobs_cli` rewrites only the run `last_run.json`
    names — so every page is written "today". That is the assumption a "rebuild an old
    day's page" command would break.
    """
    if not limit or not rows:
        return rows
    now = now or datetime.now(timezone.utc)
    stamps = db.recent_submissions(limits.window_start(limit, now).isoformat())
    out = []
    for row in rows:
        mine = stamps.get(limits.company_key(row.get("board_token")), [])
        until = limits.hold_until(mine, limit, now)
        if until is not None:
            row = {**row, "hold_until": until.isoformat(), "hold_count": len(mine),
                   "hold_window_h": limit.company_window_hours}
        out.append(row)
    return out


def run_snapshot(db: Database, run_id: str) -> dict[str, Any]:
    """Counts for one run — the whole funnel, safe to call every few seconds.

    `in_progress` keys off the pipeline phase's `runs` row, which is written by
    `_finalise_pipeline` after every output file is on disk. That makes it the one
    honest signal for "should this page keep refreshing".
    """
    scrape = db.scrape_counts(run_id)
    match = db.match_counts(run_id)
    phases = db.run_phase_stats(run_id)
    settings = _matcher_settings()

    candidates = match["rows_total"]
    jobs = scrape["jobs"]
    # Only computable once the matcher has finished: until the sentinel fires,
    # `candidates` is 0 because nothing is persisted, and jobs - 0 would report
    # every job as gated out.
    matching_done = PHASE_MATCH in phases
    gated_out = max(0, jobs - candidates) if matching_done else None

    return {
        "run_id": run_id,
        "in_progress": PHASE_PIPELINE not in phases,
        "scrape_done": PHASE_SCRAPE in phases,
        "matching_done": matching_done,
        "started_at": (phases.get(PHASE_PIPELINE) or phases.get(PHASE_SCRAPE) or {}).get("started_at"),
        "finished_at": (phases.get(PHASE_PIPELINE) or {}).get("finished_at"),
        "companies": scrape["companies"],
        "companies_with_jobs": scrape["companies_with_jobs"],
        "scrape_errors": scrape["errors"],
        "jobs": jobs,
        "gated_out": gated_out,
        "candidates": candidates,
        # Everything that cleared the title gates and still got no LLM call. Both
        # current reasons plus the pre-cutoff one, so a page spanning old and new
        # runs counts the same thing in every row.
        "over_budget": sum(
            match["by_reason"].get(r, 0)
            for r in ("rerank_below_cutoff", "llm_call_cap_reached", "rerank_below_top_k")
        ),
        # ...and the two apart, because they mean opposite things to the user. A
        # cutoff drop is a verdict and the job is retired; a cap drop is a deferral
        # and it comes back next sweep. Telling someone a retired job is "still
        # eligible" is worse than saying nothing.
        "below_cutoff": match["by_reason"].get("rerank_below_cutoff", 0),
        "cap_reached": sum(
            match["by_reason"].get(r, 0)
            for r in ("llm_call_cap_reached", "rerank_below_top_k")
        ),
        "duplicates": match["by_reason"].get("duplicate_of_cluster", 0),
        "scored": match["scored"],
        "shortlisted": match["shortlisted"],
        "top_score": match["top_score"],
        "by_reason": match["by_reason"],
        "threshold": settings["threshold"] or (phases.get(PHASE_MATCH) or {}).get("threshold"),
        "top_k": settings["top_k"],
        "model": (phases.get(PHASE_MATCH) or {}).get("model"),
        # What the scoring drew: calls, tokens, cache reads and a cost estimate.
        # None until the matcher finalises — like `model` and unlike the counts, it
        # is written once at the end — so a live page simply shows no cost figure
        # rather than a figure that climbs and then stops meaning anything.
        "usage": (phases.get(PHASE_MATCH) or {}).get("usage"),
        # Written by `orchestrate.finalise_abandoned_runs` for a sweep that was
        # killed — `--stop`, a killed shell task — rather than one that ended itself.
        "stopped": bool((phases.get(PHASE_PIPELINE) or {}).get("stopped")),
    }


def _never_scored(record: dict) -> bool:
    """True when no LLM verdict stands behind this row's relevance_score.

    Same rule as `hireshire.results_export._never_scored`, and it must stay the
    same: a row that inherited a verdict from its cluster representative *was*
    judged, just once for the whole cluster, so it keeps its number. Getting this
    wrong prints a budget drop's placeholder 0 as if the model had returned it.
    """
    if record.get("cluster_representative"):
        return False
    return bool(record.get("skipped")) or record.get("relevance_score") is None


# The two LLM-free verdicts. A row carrying either was killed by a gate that costs
# nothing to run, which is what separates the overview page's last section from the
# one above it. Cluster siblings inherit their representative's reason, so this
# catches them too — and that is right: nothing judged that cluster.
# `no_content_text` is a deferral, but like the verdicts it never cleared the gates.
_FREE_GATE_VERDICTS = ("rerank_below_cutoff", "yoe_below_requirement", "no_content_text")


def _key(record: dict) -> tuple[str, str]:
    """A posting's identity, as `(board_token, job_id)`.

    The bare `job_id` is only unique per board — Greenhouse and BambooHR both mint bare
    integers, and Workday falls back to the job *title* — which is why `postings` is
    keyed on the pair. This page has to use the same key or it will treat two
    employers' postings as one: with an id-keyed `applied_ids`, applying to one board's
    job 12345 would hide another board's job 12345 from Jobs Shortlisted entirely.
    """
    return (record.get("board_token") or "", record.get("job_id") or "")


def partition_jobs(
    records: list[dict], applied_ids: set[tuple[str, str]]
) -> tuple[list[dict], list[dict], list[dict]]:
    """Split match rows into the overview page's last three sections, in page order.

    Returns `(shortlisted, filtered, seen)`; the Jobs Applied and Needs Attention
    sections are built from the `applied` table instead, split on its status, because
    it carries the timestamp, status and reason that no `matches` row has.

    The sections are **disjoint** — every job renders exactly once. That is the whole
    point of the page: it is the only list the user has of what is left to do, and a
    job appearing in two of them would double it. Note the counts therefore do *not*
    match the tiles above, which are a cumulative funnel.

    Ordering comes free from the caller. `load_all_matches` already returns rows by
    LLM score, then cross-encoder logit, then the old wide-pass column, and a stable
    partition preserves that within each bucket.

    One asymmetry with the `relevant` tile, deliberately: the tile excludes cluster
    siblings, because they were grouped after the rerank and never competed for a
    slot. Here a sibling follows its verdict — it carries a real score copied from its
    representative and belongs beside it.

    `applied_ids` is a set of `(board_token, job_id)` pairs — see `_key`.
    """
    shortlisted: list[dict] = []
    filtered: list[dict] = []
    seen: list[dict] = []
    # Structural, not a fallback for a loader that misbehaves. Every loader returns one
    # row per posting now, because `postings` holds one — but the page's one real
    # promise should not rest on the shape of whichever query fed it.
    placed: set[tuple[str, str]] = set()

    for record in records:
        key = _key(record)
        if key in applied_ids or key in placed:
            continue
        placed.add(key)
        if (record.get("skip_reason") or "") in _FREE_GATE_VERDICTS:
            seen.append(record)
        elif record.get("shortlisted"):
            shortlisted.append(record)
        else:
            # Everything else cleared both free gates: either the LLM judged it and
            # it missed the threshold, or it never got a call for a reason that says
            # nothing about relevance — the run's cap, an API error.
            filtered.append(record)

    return shortlisted, filtered, seen


#: The same verdicts as `REASON_LABELS`, in two words. The last section is a table
#: whose other cells are a title, a company and a location, so a whole sentence would
#: either wrap every row or be clipped past the point of saying anything. It is a
#: separate table rather than a truncation of the long one because the short form is a
#: different phrase, not a prefix: "Below the relevance cutoff — the cross-encoder read
#: it and said no" does not shorten to anything useful by cutting.
#:
#: Keys come from two places and both reach this one column: `matches.skip_reason` for
#: the jobs the cutoff and the YoE gate dropped, and `jobs.gate_reason` for the title
#: gate's own three verdicts, which have no `matches` row at all.
SHORT_REASONS = {
    "title_excluded": "Title excluded",
    "title_low_relevance": "Low relevance",
    "title_no_include_match": "No keyword",
    "posted_too_old": "Too old",
    "rerank_below_cutoff": "Below cutoff",
    "yoe_below_requirement": "Experience gap",
    "llm_call_cap_reached": "Call cap",
    "duplicate_of_cluster": "Duplicate posting",
    "location_mismatch": "Wrong location",
    "no_content_text": "No description",
    "api_error": "Scoring failed",
    DECLINED_BY_USER: "You declined",
    "rerank_below_top_k": "Over budget",
}


def short_reason(reason: str | None) -> str:
    """Two words for a `skip_reason` or a `gate_reason`; an em dash for neither.

    An em dash rather than a blank or a guess: a row with no reason on it is one the
    gate dropped before the column existed, and the page says so the same way it says
    "nothing read this" in the score columns.

    An unlabelled reason falls back to the first two words of its own key, so a verdict
    nobody has added here still reads as something — the same principle as
    `reason_label`, which shows an unknown reason verbatim rather than bucketing it
    into "other". Two words, because that is what the column is for.
    """
    key = reason or ""
    if not key:
        return "—"
    if key in SHORT_REASONS:
        return SHORT_REASONS[key]
    return " ".join(key.replace("_", " ").capitalize().split()[:2])


def reason_label(reason: str | None) -> str:
    """A human phrase for a `skip_reason`, falling back to the raw value.

    Unknown reasons are shown verbatim rather than bucketed into "other": a reason
    nobody has labelled yet is exactly the one worth reading.
    """
    key = reason or ""
    return REASON_LABELS.get(key, key.replace("_", " ").capitalize() or "—")


def _pct(done: int, total: int) -> float:
    """0–100, clamped, and never a division by zero."""
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * done / total))


def progress_bars(progress: dict | None, run: dict[str, Any]) -> list[dict]:
    """The overview's three bars, from `Database.run_progress` and a `run_snapshot`.

    Returns `[]` for a run with no progress row: one made before the bars existed,
    or a phase run standalone. The page then simply has no progress block.

    Each bar's `state` is `waiting` (nothing to count yet), `running`, `done`, or
    `off` (the applier only). Once the pipeline's own run row exists every bar is
    `done` whatever its fill — a sweep that died part-way keeps the fill where it
    stopped, and that shortfall is the fact worth showing.

    The applier bar is stacked, because "handled" is not "applied": an excluded
    company or a deferral finishes a job without an application, and a bar that only
    counted submissions could never reach the end on a sweep that had one.
    """
    if not progress:
        return []
    finished = not run.get("in_progress", True)

    def state(total: int, done_when: bool) -> str:
        if finished or done_when:
            return "done"
        return "running" if total > 0 else "waiting"

    # -- scraper
    c_total = int(progress.get("companies_total") or 0)
    c_done = min(int(progress.get("companies_done") or 0), c_total) if c_total else 0
    s_note = f"{int(run.get('jobs') or 0):,} jobs in scope"
    if run.get("scrape_errors"):
        s_note += f" · {int(run['scrape_errors']):,} boards failed"
    scraper = {
        "key": "scraper", "label": "Scraper", "unit": "companies",
        "done": c_done, "total": c_total,
        "state": state(c_total, bool(run.get("scrape_done"))),
        "note": s_note if c_total else "Loading the company lists",
    }

    # -- matcher. Not done until the scrape is: the denominator is still growing.
    j_total = int(progress.get("jobs_in_scope") or 0)
    j_done = min(int(progress.get("jobs_processed") or 0), j_total)
    if j_total:
        m_note = (f"{int(run.get('scored') or 0):,} scored by the LLM · "
                  f"{int(run.get('shortlisted') or 0):,} shortlisted")
    elif run.get("scrape_done") or finished:
        m_note = "No jobs in scope this sweep"
    else:
        m_note = "Waiting for the scraper"
    matcher = {
        "key": "matcher", "label": "Matcher", "unit": "jobs",
        "done": j_done, "total": j_total,
        "state": state(j_total, bool(run.get("matching_done"))),
        "note": m_note,
    }

    # -- applier
    if not progress.get("apply_enabled"):
        applier = {
            "key": "applier", "label": "Applier", "unit": "jobs",
            "done": 0, "total": 0, "state": "off", "note": "Auto-apply is off",
        }
    else:
        a_total = int(progress.get("apply_queued") or 0)
        handled = min(int(progress.get("apply_handled") or 0), a_total)
        submitted = min(int(progress.get("submitted") or 0), handled)
        attention = min(int(progress.get("attention") or 0), handled - submitted)
        skipped = handled - submitted - attention
        if a_total:
            parts = [f"{submitted:,} applied"]
            if attention:
                parts.append(f"{attention:,} need attention")
            if skipped:
                parts.append(f"{skipped:,} skipped")
            a_note = " · ".join(parts)
        else:
            a_note = ("Nothing shortlisted this sweep" if finished
                      else "Waiting for shortlisted jobs")
        applier = {
            "key": "applier", "label": "Applier", "unit": "shortlisted",
            "done": handled, "total": a_total,
            "state": state(a_total, False),
            "note": a_note,
            "segments": [
                ("ok", _pct(submitted, a_total)),
                ("warn", _pct(attention, a_total)),
                ("skip", _pct(skipped, a_total)),
            ],
        }

    bars = [scraper, matcher, applier]
    for bar in bars:
        bar["pct"] = _pct(bar["done"], bar["total"])
    return bars


def lifetime_progress_bars(lp: dict | None, live: bool) -> list[dict]:
    """The lifetime page's bars, from `Database.lifetime_progress`. Shown always.

    Same shape as `progress_bars`, so one renderer draws both. Scraper and matcher
    are sums over every tracked sweep; while one is live its counters are inside
    those sums, so the two bars read `running` then and `done` otherwise. The
    applier is the all-time backlog of shortlisted jobs and has no running state of
    its own: its segments already say what is applied and what needs the user, and
    the empty rest of the track is what is still to do.

    Returns `[]` only for an install with no tracked sweep and no shortlist, so a
    fresh page carries no block of empty bars.
    """
    if not lp:
        return []
    sweeps = int(lp.get("sweeps") or 0)
    shortlisted = int(lp.get("shortlisted") or 0)
    if not sweeps and not shortlisted:
        return []
    stage = "running" if live else "done"
    across = (f"across {sweeps:,} sweep{'s' if sweeps != 1 else ''}" if sweeps
              else "No sweeps tracked yet")

    c_total = int(lp.get("companies_total") or 0)
    j_total = int(lp.get("jobs_in_scope") or 0)
    submitted = min(int(lp.get("submitted") or 0), shortlisted)
    attention = min(int(lp.get("attention") or 0), shortlisted - submitted)
    pending = shortlisted - submitted - attention

    parts = [f"{submitted:,} applied"]
    if attention:
        parts.append(f"{attention:,} need attention")
    parts.append(f"{pending:,} not yet applied")

    # The scraper bar prints unique jobs rather than companies: summed across
    # sweeps, a company count (190,416) says nothing a user can use. Unique jobs has
    # no "out of", so the fill still tracks companies checked — the only measure of
    # how far a live scrape has got — and `count` replaces only the printed figure.
    unique = int(lp.get("unique_jobs") or 0)
    bars = [
        {"key": "scraper", "label": "Scraper", "unit": "companies",
         "done": min(int(lp.get("companies_done") or 0), c_total), "total": c_total,
         "count": f"{unique:,} unique jobs",
         "state": stage if c_total else "waiting", "note": across},
        {"key": "matcher", "label": "Matcher", "unit": "jobs",
         "done": min(int(lp.get("jobs_processed") or 0), j_total), "total": j_total,
         "state": stage if j_total else "waiting", "note": across},
        {"key": "applier", "label": "Applier", "unit": "shortlisted",
         "done": submitted + attention, "total": shortlisted,
         "state": "done" if shortlisted else "waiting",
         "note": " · ".join(parts) if shortlisted else "Nothing shortlisted yet",
         "segments": [("ok", _pct(submitted, shortlisted)),
                      ("warn", _pct(attention, shortlisted))]},
    ]
    for bar in bars:
        bar["pct"] = _pct(bar["done"], bar["total"])
    return bars


def day_run_ids(db: Database, day: str) -> list[str]:
    """Every sweep that belongs to one calendar day, newest first.

    The day is a *local* date, and `run_id` is UTC, so this cannot be a SQL prefix or
    a range — it buckets each run id through `run_ids.day_of_run_id`, which is by
    construction the same composition that named the run's folder. That is what makes
    it impossible for a sweep to sit in the day folder and be missing from the day
    page's numbers.

    Returns `[]` for a day with no sweeps, and the callers below treat that as "a day
    with nothing in it" rather than as "no scope" — see `overview_snapshot`.
    """
    if not day:
        return []
    return [r for r in db.known_run_ids() if run_id_utils.day_of_run_id(r) == day]


def day_summary(db: Database, run_ids: list[str]) -> dict[str, Any]:
    """What the day page prints where the run page prints `Took`.

    `sweeps` is `len(run_ids)`, not a query: that list *is* the scope, so anything
    else could disagree with the page it labels. (`lifetime_progress`'s own `sweeps`
    counts `run_progress` rows only, so it can read lower — a phase run made
    standalone has no row there. The bars want that one; the tile wants this one.)

    `avg_seconds` is the mean over the sweeps that have **both** timestamps, and
    `None` when none do — never 0, which `render.humanise_seconds` would print as a
    measured `0s`. Three things it deliberately does not hide:

    * A sweep still in flight has no pipeline `runs` row at all, so it counts in
      `sweeps` and not in the average. The two tiles therefore do not multiply out to
      the day, and `measured` is what lets the tooltip say so.
    * A killed sweep's `finished_at` is its last progress heartbeat, not its real end,
      so its span is an undercount.
    * A marker-less orphan can have no `started_at`, so a row with a null on either
      side is skipped rather than read as zero.

    Parsed with the same tolerance `render.duration` uses, because these strings come
    from three producers in three shapes — see `Database.pipeline_spans`.
    """
    spans = db.pipeline_spans(run_ids) if run_ids else []
    seconds: list[float] = []
    for row in spans:
        start, end = row.get("started_at"), row.get("finished_at")
        if not start or not end:
            continue
        try:
            a = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
            b = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if a.tzinfo is None:
            a = a.replace(tzinfo=timezone.utc)
        if b.tzinfo is None:
            b = b.replace(tzinfo=timezone.utc)
        delta = (b - a).total_seconds()
        if delta >= 0:
            seconds.append(delta)
    return {
        "sweeps": len(run_ids),
        "measured": len(seconds),
        "avg_seconds": (sum(seconds) / len(seconds)) if seconds else None,
    }


# Caps on what the overview page renders. A closed `<details>` still costs its full
# DOM, so an uncapped lifetime page on a mature install would be tens of megabytes
# reloading itself every fifteen seconds. The summaries print the true count either
# way, so a capped list says how much it is not showing — for the last section that
# takes `Database.count_seen`, because its rows are loaded with a LIMIT.
MAX_JOB_ROWS = 300
MAX_TAIL_ROWS = 5000
# Jobs Filtered is the big section a user scrolls for recent misses, so it gets its
# own, larger cap and is filled newest posting first rather than best score first.
MAX_FILTERED_ROWS = 1000


def _posted_epoch(record: dict) -> float:
    """Posting time as epoch seconds for a newest-first sort; 0 when unreadable."""
    value = record.get("posted_at")
    try:
        when = datetime.fromisoformat(str(value))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


def overview_snapshot(
    db: Database,
    run_id: str | None = None,
    live: bool | None = None,
    run: dict[str, Any] | None = None,
    records: list[dict] | None = None,
    progress: dict | None = None,
    run_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Everything the overview page renders, at one of three scopes.

    The scope is chosen by which of the two id arguments is given, and they are
    mutually exclusive:

    * `run_id` — the per-sweep page beside that run's CSVs.
    * `run_ids` — one calendar day, inside that day's folder. A **list**, from
      `day_run_ids`; `[]` means a day with no sweeps and must render zeros, which is
      why every branch here tests `is not None` rather than truthiness.
    * neither — the lifetime page at the results root.

    They go through different loaders — one run's rows are already indexed and cheap,
    a day's and the install's need grouping and a cap — but come back in the same
    shape, so the renderer is written once.

    Applications are the one figure that cannot be scoped cleanly: `applied` has no
    `run_id`. At run scope it means "applications to jobs this sweep saw", and at day
    scope "applications to jobs this day's sweeps saw" — which can include one made
    weeks later or weeks earlier. That is the closest honest reading at every scope
    and the same rule `overview_counts` applies.

    `run` lets a caller hand in a `run_snapshot` it already has, and `records` the
    rows from `load_all_matches`. `reporting.refresh` has both a few lines earlier and
    always passes them: the reports rebuild on a clock for the whole length of a
    sweep, so re-deriving either here would double that work ~300 times a run.

    `progress` differs by scope. On the run page it is `Database.run_progress` and
    the bars are that sweep's, kept after it finishes as a record of where each stage
    ended. On the lifetime page it is `Database.lifetime_progress` and the bars are
    lifetime totals, shown always — live or not, because they describe the install
    rather than any one sweep. The day page is the lifetime shape narrowed to the
    day's runs: `lifetime_progress(run_ids=…)`, rendered by the same builder.
    """
    counts = db.overview_counts(run_id, run_ids=run_ids)
    # The `applied` table feeds two sections. A submission goes under Jobs Applied;
    # every other status — `error`, `excluded`, or one nobody has named yet — is an
    # application that needs the user, so it goes under Needs Attention rather than
    # vanishing. `excluded` is the one no session produces: the applier wrote it
    # itself because the employer's portal needs an account login.
    # Both halves stay in `applied_ids`, so neither reappears under Shortlisted.
    # Keyed `(board_token, job_id)` like the table itself — see `_key`.
    attempts = db.load_applied_matches(run_id, run_ids=run_ids)
    applied = [r for r in attempts if r.get("applied_status") == "submitted"]
    attention = [r for r in attempts if r.get("applied_status") != "submitted"]
    applied_ids = {_key(r) for r in attempts}

    if run_id:
        rows = db.load_all_matches(run_id) if records is None else records
    else:
        # One call, one row per job — the loader picks each job's canonical row and
        # ranks judged jobs ahead of the rest. This was two calls, one per half, and
        # each deduped only within itself: a job holding both a stale deferral and a
        # later verdict satisfied both and was listed twice, under contradicting
        # labels. The single limit covers both ends of the old pair because the
        # ordering puts the judged block first.
        #
        # Day scope is the same call narrowed to the day's runs, which filters on
        # `scored_run_id` — the sweep that reached the verdict the row carries. The
        # limit is the lifetime one; over-generous for a day, which is the safe
        # direction.
        rows = db.load_lifetime_matches(
            limit=MAX_TAIL_ROWS + MAX_JOB_ROWS * 2 + len(attempts),
            run_ids=run_ids,
        )

    shortlisted, filtered, seen = partition_jobs(rows, applied_ids)
    if run_id:
        # One run's rows are all loaded, so the count is exact; only the order changes.
        filtered.sort(key=_posted_epoch, reverse=True)
        filtered_total = len(filtered)
    else:
        # The limited load above ranks by score, so its filtered slice is the all-time
        # best, not the newest, and its length is not the section's size.
        filtered, filtered_total = db.load_filtered_matches(
            MAX_FILTERED_ROWS + len(attempts), _FREE_GATE_VERDICTS, run_ids=run_ids)
        filtered = [r for r in filtered if _key(r) not in applied_ids]
    shown_shortlisted = mark_holds(db, shortlisted[:MAX_JOB_ROWS], _company_limit())

    # The title-gate rejections — postings nothing ever scored, so `match_json` is
    # NULL. They carry no score, so appending them after the rows that do keeps the
    # blanks at the bottom of the last section. The half above is filtered by the sweep
    # that reached a verdict (`scored_run_id`), this half by the sweep that first laid
    # eyes on the posting (`first_run_id`); `load_unmatched_jobs` says why the two
    # differ.
    seen += [
        r for r in db.load_unmatched_jobs(run_id, MAX_TAIL_ROWS, run_ids=run_ids)
        if _key(r) not in applied_ids
    ]

    snapshot: dict[str, Any] = {
        "run_id": run_id,
        "counts": counts,
        "applied": applied[:MAX_JOB_ROWS],
        "applied_total": len(applied),
        "attention": attention[:MAX_JOB_ROWS],
        "attention_total": len(attention),
        "shortlisted": shown_shortlisted,
        "shortlisted_total": len(shortlisted),
        "filtered": filtered[:MAX_FILTERED_ROWS],
        "filtered_total": filtered_total,
        "seen": seen[:MAX_TAIL_ROWS],
        # Counted, not `len(seen)`: the list stops at MAX_TAIL_ROWS and on a lifetime
        # page the section is routinely larger than that.
        "seen_total": db.count_seen(run_id, _FREE_GATE_VERDICTS, run_ids=run_ids),
        "started_at": None,
        "finished_at": None,
        "usage": None,
        "progress": [],
    }

    if run_id:
        snapshot["scope"] = "run"
        run = run if run is not None else run_snapshot(db, run_id)
        snapshot["progress"] = progress_bars(progress, run)
        snapshot["started_at"] = run.get("started_at")
        snapshot["finished_at"] = run.get("finished_at")
        snapshot["usage"] = run.get("usage")
        snapshot["stopped"] = bool(run.get("stopped"))
        snapshot["live"] = run.get("in_progress") if live is None else live
    else:
        # Neither aggregate page has a run of its own to ask about, and scanning every
        # run for one still in progress would count a crashed sweep as live forever.
        # The caller knows — `reporting.refresh` is always driven by a live run — so
        # it passes the answer in, and the default is the safe one.
        snapshot["live"] = bool(live)
        snapshot["progress"] = lifetime_progress_bars(progress, snapshot["live"])
        if run_ids is not None:
            # `started_at`, `finished_at`, `usage` and `stopped` stay as initialised
            # above: every one of them is a fact about a single sweep, and leaving
            # them is what keeps `Took` and `Est. cost` off this page without the
            # renderer needing a second condition.
            snapshot["scope"] = "day"
            snapshot.update(day_summary(db, run_ids))
        else:
            snapshot["scope"] = "lifetime"
    return snapshot
