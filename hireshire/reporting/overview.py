"""The overview page: four numbers over five collapsible lists.

The other two reports explain themselves at length, and that is the right call for
a diagnostic someone opens when a sweep did something surprising. This one is for
the other 95% of the time, when the question is just *what have I got*. So it
explains nothing: past one line naming the scope and telling the reader the sections
open, the only sentences on the page are the judge's own rationales, and those appear
only inside a job the reader opened. That line earns its place because everything is
collapsed by default — without it the accordions read as headings rather than as
things to click.

Tiles and sections run in the same order and use the same words, but they count
differently and are *meant* to: the tiles are a cumulative funnel (every shortlisted
job is also a relevant one), the sections are a **partition** — a job renders in
exactly one of them. The page is the user's only list of what is left to do, so a job
appearing twice would double it. `data.partition_jobs` owns that split.

All three scopes render from the same code and differ only in the data they are
handed, with one exception, and it is the same fact stated three ways: how long it
took belongs to a sweep, not to a day or an install. So the run page alone gets
``Took``; the day page answers the two questions that *are* about a day — how many
sweeps, and how long each took on average; and the lifetime page gets neither,
because a mean over months is not a number anyone acts on. ``Took`` used to have a
companion, an ``Est. cost`` tile, and ``render.SHOW_COST`` is what turned that one
off — the figure was the Claude CLI's own list-price estimate and read on the page as
a bill.

Written at two scopes from one renderer:

* ``Dashboard_Lifetime.html`` at the results root — every sweep this install has done.
* ``Dashboard_Day_<YYYY-MM-DD>.html`` in a day folder — that day's sweeps, how many
  there were and how long each one took on average.

`build()` can still render a single sweep (the ``Took`` tile), but nothing writes a
per-run page any more: the day page covers it.

Both are complete local documents opened over ``file://`` and never published, which
is what licenses their meta refresh: a published page could not reload itself.

Every section reads the same way — a filter box, six aligned columns under a sticky
header, and a bounded scroll box — because three of them used to be unbounded flat
lists beside one that was not, and a sweep with 300 filtered jobs made the page a
wall. The rows stay native ``<details>``/``<summary>``: keyboard support for free,
correct in the quirks mode that opening a local file puts some browsers in, and — the
load-bearing part — they fire the ``toggle`` event that ``_STATE_SCRIPT`` needs to
put the reader's open rows back after a refresh. A click-handled table row fires
none, which is why this is a grid and not a table.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hireshire.applier import reasons
from hireshire.reporting import data
from hireshire.reporting.render import (
    SHOW_COST,
    document,
    duration,
    e,
    humanise_seconds,
    listing,
    local_time,
    num,
    rubric_rows,
    usd,
)
from hireshire.storage.db import DECLINED_BY_USER

logger = logging.getLogger(__name__)

TITLE = "HireShire"
LIFETIME_NAME = "Dashboard_Lifetime.html"
# `Dashboard_Day_` rather than `Dashboard_<date>`: the filenames are the only place these pages
# name themselves to a user, and a directory listing should say which is which. The
# capital D also clears the two case-sensitive guards against the deleted
# `dashboard.html` (`tests/test_reporting.py`, `tests/test_plugin_shell.py`).
DAY_PREFIX = "Dashboard_Day_"

# Long enough not to thrash a browser, short enough to feel live against an engine
# that rewrites the file every ten seconds.
REFRESH_S = 15

OVERVIEW_CSS = """
.acc { border-top: 1px solid var(--rule); }
.acc:last-of-type { border-bottom: 1px solid var(--rule); }
.acc > summary {
  display: flex; align-items: center; justify-content: space-between; gap: 1rem;
  padding: 1.15rem .25rem; cursor: pointer; font-size: 1.05rem; font-weight: 600;
  list-style: none;
}
.acc > summary::-webkit-details-marker { display: none; }
.acc > summary::after {
  content: "+"; font-family: "IBM Plex Mono", monospace; font-size: 1.1rem;
  font-weight: 400; color: var(--ink-faint); line-height: 1;
}
.acc[open] > summary::after { content: "\\00d7"; }
.acc > summary:hover { color: var(--accent); }
.acc > summary .n {
  font-family: "IBM Plex Mono", monospace; font-size: .8rem; font-weight: 500;
  color: var(--ink-faint); margin-left: .5rem;
}
.acc-body { padding: 0 .25rem 1.25rem; }

/* One job inside an accordion: six columns closed, the judge's reasoning open.
   The grid template is declared once for the header and the rows together — they
   are two *separate* grid containers, so the columns line up only while the
   template, the gap and the horizontal padding match in both. Edit one, edit both. */
.job-head, .job > summary {
  display: grid;
  grid-template-columns: 3rem minmax(12rem, 1fr) 8rem 7.5rem minmax(6rem, 11rem) 4rem 4.5rem;
  gap: 1rem; align-items: baseline;
}
/* BASE_CSS's sticky rule is `.scroll-y thead th`, which is table-only, so a grid
   header needs its own. `.job-head` is a direct child of the `overflow: auto` box,
   which is what makes that box the scrollport it sticks to — an intermediate
   wrapper with its own `overflow` would break it. The opaque background and the
   z-index are not decoration: without them the rows scroll through the header. */
.job-head {
  position: sticky; top: 0; z-index: 1;
  background: var(--panel); border-bottom: 1px solid var(--rule);
  padding: .55rem .25rem;
  font-family: "IBM Plex Mono", monospace; font-size: .64rem; font-weight: 600;
  letter-spacing: .1em; text-transform: uppercase; color: var(--ink-faint);
}
.job-head span:nth-child(1),
.job-head span:nth-child(6),
.job-head span:nth-child(7) { text-align: right; }

.job { border-top: 1px solid var(--rule); }
/* The header already draws that rule; two of them read as a gap. */
.job-head + .job { border-top: none; }
/* An author `display` rule beats the UA's `[hidden]` rule, so the filter says out
   loud that a hidden row is gone rather than relying on nobody adding one. */
.job[hidden] { display: none; }
.job > summary { padding: .7rem .25rem; cursor: pointer; list-style: none; }
.job > summary::-webkit-details-marker { display: none; }
.job > summary:hover .job-t { color: var(--accent); }
/* An ad has no columns to line up: a title over one sub-line, not the job grid. */
.job.ad > summary { display: block; }
.job.ad .job-body { padding-left: .25rem; }

.job-i {
  font-family: "IBM Plex Mono", monospace; font-variant-numeric: tabular-nums;
  font-size: .75rem; color: var(--ink-faint); text-align: right;
}
.job-s {
  font-family: "IBM Plex Mono", monospace; font-variant-numeric: tabular-nums;
  font-size: 1.15rem; font-weight: 600; text-align: right;
}
.job-s.hit { color: var(--accent); }
.job-t { font-size: 1.02rem; line-height: 1.35; min-width: 0; }
/* The type the old single `.job-m` blob carried, now shared by the three cells and
   the sub-line that took over what it used to concatenate. */
.job-c, .job-p, .job-l, .job-x, .job-sub {
  font-family: "IBM Plex Mono", monospace; font-size: .68rem; letter-spacing: .07em;
  text-transform: uppercase; color: var(--ink-faint); white-space: nowrap;
}
/* A grid item defaults to `min-width: auto`, which refuses to shrink below its
   content — without this the ellipsis never fires and "Hyderabad, Telangana, India
   ; Bengaluru, Karnataka, India ; …" comes back as a horizontal scrollbar, which is
   the problem the `.scroll-y td:nth-child(3)` and `(5)` rules below were written
   for — the same two columns, capped at the same widths. */
.job-c, .job-l { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.job-x { font-variant-numeric: tabular-nums; text-align: right; }
/* A whole sentence, so it wraps where the cells above it do not. */
.job-sub { display: block; margin-top: .25rem; white-space: normal; }
.job-sub.warn { color: var(--warn); }

/* A block child of `.job`, not a grid item — so it spans the full width for free,
   inherits body typography rather than a table cell's nowrap, and simply makes the
   scroll box's content taller when it opens. The left padding lines it up under the
   title column: 3rem of rank plus the 1rem gap. */
.job-body { padding: .25rem .25rem 1.5rem 4rem; }
.job-body a.src {
  font-family: "IBM Plex Mono", monospace; font-size: .7rem; letter-spacing: .08em;
  text-transform: uppercase; color: var(--accent); text-decoration: none;
}
.job-body a.src:hover { text-decoration: underline; }
/* The two outcomes the user can record by hand, on the footer line beside the
   posting link. Deliberately not in the summary row: a <button> inside <summary>
   fights the element's own activation behaviour, and the six-column grid has no free
   cell — a seventh would have to be added to all five sections to hold them. */
.job-act { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; margin-top: 1.4rem; }
.job-mark {
  font-family: "IBM Plex Mono", monospace; font-size: .7rem; letter-spacing: .08em;
  text-transform: uppercase; cursor: pointer; color: var(--ink-soft);
  background: none; border: 1px solid var(--rule); border-radius: 3px;
  padding: .35rem .6rem;
}
.job-mark:hover { color: var(--ink); border-color: var(--ink-faint); }
.job-mark[data-mark="applied"]:hover { color: var(--accent); border-color: var(--accent); }
.job-mark[data-mark="declined"]:hover { color: var(--warn); border-color: var(--warn); }
.job-mark.done { color: var(--accent); border-color: var(--accent); }
/* The theme toggle, at the right-hand end of the subtitle row. BASE_CSS already defines
   every colour for an explicit `data-theme` stamp, so this control adds no colours of
   its own — its whole job is to write that attribute. It stays hidden until the head
   script stamps `data-hs-js`: a button that cannot work is worse than no button. */
.theme-toggle { display: none; }
:root[data-hs-js] .theme-toggle {
  display: inline-flex; align-items: center; gap: .4rem; margin-left: auto;
  font-family: "IBM Plex Mono", monospace; font-size: .7rem; letter-spacing: .08em;
  text-transform: uppercase; cursor: pointer; color: var(--ink-soft);
  background: none; border: 1px solid var(--rule); border-radius: 3px;
  padding: .3rem .55rem;
}
.theme-toggle:hover { color: var(--ink); border-color: var(--ink-faint); }
/* Which of the two labels shows is decided in CSS, not by script. The server cannot know
   the reader's theme, so a script-written label would flash the wrong word on every one
   of the meta refresh's reloads. Same three-place pattern as the tokens: the media query
   needs the explicit-light escape hatch, and the explicit dark stamp needs its own rule,
   or a stamped page keeps offering the theme it is already on. */
.theme-toggle .t-off { display: none; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) .theme-toggle .t-on { display: none; }
  :root:not([data-theme="light"]) .theme-toggle .t-off { display: inline; }
}
:root[data-theme="dark"] .theme-toggle .t-on { display: none; }
:root[data-theme="dark"] .theme-toggle .t-off { display: inline; }
/* The fallback when neither clipboard route is available: the command itself, so the
   user can select it by hand. Selected for them by the script. */
.job-cmd {
  font-family: "IBM Plex Mono", monospace; font-size: .72rem; color: var(--ink-soft);
  background: var(--panel); border: 1px solid var(--rule); border-radius: 3px;
  padding: .3rem .45rem; user-select: all; word-break: break-all;
}
@media (max-width: 34rem) {
  /* The header is a desktop affordance: at this width the row wraps to three lines
     and six column labels would line up with nothing. */
  .job-head { display: none; }
  .job > summary { grid-template-columns: 2.5rem 1fr 3.5rem; }
  .job-c, .job-p, .job-l { grid-column: 2; white-space: normal; overflow: visible; }
  /* The one number that only means anything beside other rows. A phone-width
     reader is not comparing cross-encoder logits. */
  .job-x { display: none; }
  .job-body { padding-left: .25rem; }
}

.empty { color: var(--ink-faint); font-family: "IBM Plex Mono", monospace; font-size: .8rem; padding: .5rem .25rem 1rem; }

/* The one instruction on the page. Everything collapses by default, so without it
   the accordions read as headings rather than as things to click. */
.hint { color: var(--ink-faint); font-size: .92rem; margin: 0 0 2.25rem; }

/* The three stage bars, above the tiles. Pure markup — the meta refresh is what
   moves them — so a width is the whole animation. The running stage keeps the
   accent and a finished one goes neutral, so the eye lands on what is moving. The
   applier's segments keep their colours when done: there they mean applied versus
   needs attention, not progress. */
.prog {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
  gap: 1.25rem 2rem; margin: 2rem 0 0;
}
.bar-head { display: flex; justify-content: space-between; align-items: baseline; gap: .75rem; }
.bar-l { font-weight: 600; font-size: .95rem; }
.bar-n {
  font-family: "IBM Plex Mono", monospace; font-variant-numeric: tabular-nums;
  font-size: .75rem; color: var(--ink-faint); white-space: nowrap;
}
.bar-track { display: flex; height: 6px; background: var(--rule); border-radius: 3px; overflow: hidden; margin: .45rem 0 .4rem; }
.bar-fill { height: 100%; background: var(--accent); }
.bar.is-done .bar-fill.solo { background: var(--ink-faint); }
.bar-fill.warn { background: var(--warn); }
.bar-fill.skip { background: var(--ink-faint); opacity: .55; }
.bar-note {
  display: block; font-family: "IBM Plex Mono", monospace; font-size: .68rem;
  letter-spacing: .07em; text-transform: uppercase; color: var(--ink-faint);
}

/* The last section is a real table, so its columns size themselves to their content
   while `th, td` are nowrap — and a column that cannot shrink pushes everything to its
   right off the edge of the box. Locations run to "Hyderabad, Telangana, India ;
   Bengaluru, Karnataka, India ; …" and an uncapped one used to push the cross-encoder
   score, the column the table is *sorted by*, out of sight.

   Both caps are the widths the OTHER four sections already use — `8rem` for company
   and the `11rem` ceiling of `minmax(6rem, 11rem)` for location, from the grid
   template above. That is the point rather than a coincidence: the whole layout is
   one column set repeated down the page, so the section that renders it as a table
   should come out at the same widths as the three that render it as a grid.

   Three columns rather than one is what the Reason and action columns cost. Together
   they take ~230px the six-column table did not, and on real data — long locations,
   and company slugs up to 15rem — one cap was no longer enough: the "I applied"
   button, the last column, went off the right edge. Anything past a cap was already
   being ellipsized.

   The title floor is the third, and the only one that is a `min-width` rather than a
   max: BASE_CSS gives `td.wide` 18rem, which was right for the six-column table and is
   the one column that then refused to give the last 16px back. `12rem` is the same
   floor the grid gives it, and this table is `td.wide`'s only user, so the override is
   local despite the shared selector. Title is also the one cell that wraps, so with a
   floor rather than a ceiling it takes whatever the bounded columns leave. */
.scroll-y td:nth-child(3) { max-width:  8rem; overflow: hidden; text-overflow: ellipsis; }
.scroll-y td:nth-child(5) { max-width: 11rem; overflow: hidden; text-overflow: ellipsis; }
.scroll-y td.wide { min-width: 12rem; }

/* The last section's Reason cell and its trailing action cell. Both take their colour
   from the same tokens as everything else, so the theme toggle restamping
   `data-theme` reaches them too. The action column is sized to its button and holds
   nothing else, which is what keeps it from stealing width from the title. */
.scroll-y td.reason { color: var(--ink-faint); }
.scroll-y td.act, .scroll-y th.act { width: 1%; text-align: right; }
"""


def day_overview_name(day: str) -> str:
    return f"{DAY_PREFIX}{day}.html"


# The one column set, and the whole point of the layout: the same six labels over
# every section, so a reader scanning down the page never has the columns move under
# them. Three sections render it as a sticky grid row over a list of `<details>`; the
# last renders the same labels as a real `<thead>` over a script-built table.
#
# No classes on the header cells. Alignment is a property of the *column*, so
# `nth-child` does it and a renamed data class cannot silently unalign the header.
_JOB_HEAD = (
    '<div class="job-head">'
    "<span>#</span><span>Title</span><span>Company</span><span>Posted</span>"
    "<span>Location</span><span>LLM</span><span>Cross</span>"
    "</div>"
)


def _cross(job: dict) -> str:
    """The cross-encoder logit to two places, or an em dash where none was taken.

    The same formatting as `_tail_payload`'s `x` key, so the Cross column reads
    identically in all four sections.
    """
    value = job.get("rerank_score")
    if value is None:
        return "—"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "—"


def _epoch(value: Any) -> str:
    """A posting date as epoch seconds for the sort key, or `""` when there is none.

    Epoch rather than the stored ISO string because those strings carry mixed offsets
    and would not sort lexically. A naive timestamp is read as UTC. Never raises — a
    bad date costs the row its place in a date sort, not the page.
    """
    if not value:
        return ""
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return str(int(when.timestamp()))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


#: Where a Needs Attention reason is cut. Long enough for "Required question: <the
#: question's own wording> (not on resume)", short enough to stay one line on a laptop.
_REASON_CHARS = 140

#: Reasons whose row still has a real LLM verdict behind `relevance_score`, so the
#: score column prints a number rather than an em dash.
#:
#: Deliberately WIDER than `_job_entry`'s `judged`, which asks a different question:
#: whether to print a reason label under the title. The two used to be one tuple, and
#: merging them again silently breaks one of them. `location_mismatch` needs both — the
#: score, because the judge really did read the posting, and the label, because Jobs
#: Filtered is the section whose entire question is why a job is there. A job the user
#: declined by hand needs both for the same two reasons.
_SCORED_REASONS = ("", "duplicate_of_cluster", "location_mismatch", DECLINED_BY_USER)


def _attention_reason(job: dict) -> tuple[str, str]:
    """`(line, full)`: the one line saying why an application needs the user, and the
    whole message for its tooltip.

    The line is the cause's fixed label from `reasons` whenever the stored text maps
    onto one — rows written before the labels existed carry free-form and even
    paragraph-length messages, and a model can ignore an instruction. The stored text
    is never rewritten: it stays whole in `full`, the only place its detail survives.

    Text no label accounts for is cut at a word, not at a sentence: on the first real
    render, splitting on ". " cut "can you get a U.S. security clearance" at "U.S.".
    """
    full = " ".join((job.get("applied_error") or "").split())
    label = reasons.short_label(job.get("applied_status"), full)
    if label:
        return label, full
    if not full:
        return "Not submitted — open the posting to finish it.", ""
    if len(full) <= _REASON_CHARS:
        return full, full
    cut = full[:_REASON_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:—-")
    return cut + "…", full


#: The slash command the buttons put on the clipboard. A `file://` page cannot write to
#: SQLite — browsers give a local document no database and no socket — so the page hands
#: the user a command instead of pretending to record anything itself. `/hireshire:mark-applied`
#: then does the write and rebuilds this page.
_MARK_COMMAND = "/hireshire:mark-applied"

#: The two outcomes, as (action, label). `applied` counts toward the Jobs applied tile;
#: `declined` writes no application at all and files the job under Jobs Filtered.
#:
#: Which of the two a section offers is not cosmetic. A job the funnel already dropped
#: has no `applied` row and is not shortlisted, so `Database.decline_job` would delete
#: nothing and un-shortlist nothing — offering it there would hand the user a command
#: that reports `nothing_to_change`. `_APPLIED_ONLY` is that subset.
_MARK_ACTIONS = (
    ("applied", "I applied to this"),
    ("declined", "Not pursuing this"),
)

#: For the two sections holding jobs the funnel dropped: Jobs Filtered and the tail.
_APPLIED_ONLY = _MARK_ACTIONS[:1]

#: The same action in the last section, which is a table cell rather than a row body
#: and has room for two words. Spelled once here rather than inline in `_SCRIPT`, so
#: the label and the action it carries cannot drift apart.
_TAIL_MARK_LABEL = "I applied"


def _mark_buttons(job_id: str | None, actions=_MARK_ACTIONS) -> str:
    """The hand-recorded outcomes a section offers, as buttons carrying data and no
    inline script."""
    if not job_id:
        return ""
    return "".join(
        f'<button type="button" class="job-mark" data-mark="{action}" '
        f'data-job="{e(job_id)}">{label}</button>'
        for action, label in actions
    )


def _job_entry(job: dict, rank: int, applied: bool = False,
               attention: bool = False) -> str:
    """One job as a `<details>`: a six-column row closed, the rationales open.

    Still a native `<details>` with a stable id, and that is not a style choice.
    `<summary>` is focusable and Enter/Space toggles it with no script at all. And
    `_STATE_SCRIPT` puts the open set back after the meta refresh by listening for
    `toggle` on elements whose `tagName` is `DETAILS` — a row built as a
    click-handled table row fires no such event, so every refresh would shut the job
    whose reasoning the reader was halfway through.

    `rank` is stamped here rather than counted in the browser so it survives
    filtering, the same rule the last section's script follows: row 214 stays row
    214 rather than becoming "the third result for nurse".

    The score is an em dash whenever no verdict actually stands behind it. A cluster
    sibling counts as judged — one call, copied to every member — but only when the
    representative *returned* something: one whose representative hit an API error
    inherits that failure and a placeholder `relevance_score` of 0. Six such rows
    printed a bold "0" beside a real job on the first render against live data, which
    reads as "the model judged this worthless" and is the exact misreading the
    results CSV leaves `llm_score` blank to avoid.
    """
    reason = job.get("skip_reason") or ""
    score = job.get("relevance_score") if reason in _SCORED_REASONS else None
    shortlisted = bool(job.get("shortlisted"))
    url = job.get("absolute_url") or ""
    title = job.get("title") or ""
    company = job.get("board_token") or ""
    where = job.get("location") or ""

    # The two facts that cannot be a column and would be a lie as one: a reason label
    # is a whole sentence, and the applied stamp is a status plus a timestamp. Both
    # sit under the title, which keeps the six columns scannable and — the part that
    # matters — keeps a *why* on the section whose only question is why.
    # A cluster sibling is labelled too: it carries a real score copied from its
    # representative, and without the line a high score here reads as unexplained.
    sub = data.reason_label(reason) if reason else ""
    # The location the applier's session actually read off the page. Worth naming: the
    # bare label says a job is out of scope, this says which place put it there, and
    # the alternative is reopening the posting to find out. Absent on rows written
    # before the applier recorded it, and on any skip where the page text was unreadable.
    if reason == "location_mismatch" and job.get("applier_location"):
        sub = f'{sub} — page says "{job["applier_location"]}"'
    tip = ""
    if attention:
        # The reason replaces the funnel's label: this job cleared the funnel, and
        # the only question left is what the user has to do about it.
        line, full = _attention_reason(job)
        sub = f"{line} · {local_time(job.get('applied_at'))}"
        tip = f' title="{e(full)}"' if full != line else ""
    elif applied:
        # Where it came from, when it is not the sweep that found it. A backlog job may
        # be many sweeps old — at a 4-hour poll, up to ~18 — so the clause names no run.
        # Absent on rows written before the applier recorded it, which read as ordinary
        # applications because the fact was never stored and cannot be recovered.
        status = job.get("applied_status") or "applied"
        stamp = f"{status} {local_time(job.get('applied_at'))}"
        origin = reasons.FROM_BACKLOG if job.get("applied_from_backlog") else ""
        sub = " · ".join(x for x in (sub, stamp, origin) if x)
    elif shortlisted and job.get("hold_until"):
        # Held by the per-company cap (`data.mark_holds`). Without this line a held job
        # reads exactly like one the applier simply has not reached yet.
        sub = f"{reasons.COMPANY_LIMIT} · retries after {local_time(job['hold_until'])}"
        tip = ' title="{}"'.format(e(reasons.company_limit_detail(
            job.get("hold_count") or 0, company, job.get("hold_window_h") or 0)))
    elif shortlisted and job.get("apply_deferred_at"):
        # The last session had no browser tools, so it reached no verdict and wrote no
        # status (`postings.apply_deferred_at`). Same problem as the hold above: without
        # a line this reads as a job the applier has not got to, when in fact it is
        # being retried every sweep.
        #
        # AFTER the hold branch on purpose. A held job is not being retried this sweep,
        # so the hold is the more specific statement and has to win; a job can carry
        # both, because the cap is re-read per launch while the note is left from last
        # time.
        when = local_time(job["apply_deferred_at"])
        sub = f"{reasons.BROWSER_RETRYING} · retried each sweep (last tried {when})"
        tip = ' title="{}"'.format(e(reasons.browser_retry_detail(when)))
    sub_cls = "job-sub warn" if attention else "job-sub"
    sub_html = f'<span class="{sub_cls}"{tip}>{e(sub)}</span>' if sub else ""

    # Lowercased server-side so filtering is one `indexOf` per row per keystroke,
    # with no allocation. Space-separated to match the last section's
    # `(r.t + " " + r.c + " " + r.l)`, so one query behaves the same in every box.
    hay = " ".join(x for x in (title, company, where, sub) if x).lower()

    body = (
        rubric_rows(job, data.RUBRIC)
        + listing(job, "match_reasons", "What matched", "good")
        + listing(job, "disqualifiers", "What counted against it", "bad")
    )
    # The footer line: the posting, and — where the user is the one who has to act —
    # the two outcomes they can record about it.
    actions = ""
    if url:
        actions += f'<a class="src" href="{e(url)}" target="_blank" rel="noopener">Open posting →</a>'
    if attention or (shortlisted and not applied):
        actions += _mark_buttons(job.get("job_id"))
    elif not applied:
        # Jobs Filtered: the funnel said no, and the user may have applied anyway. Only
        # that one outcome — the job is already retired, so there is nothing for
        # "not pursuing" to change. A finished application gets neither, which is what
        # the `applied` guard is for.
        actions += _mark_buttons(job.get("job_id"), _APPLIED_ONLY)
    if actions:
        body += f'<div class="job-act">{actions}</div>'

    # The two sort keys `_FILTER_SCRIPT` reads. `data-llm` is the score this row
    # *displays*, so a placeholder 0 behind an em dash is blank and sorts last rather
    # than ranking as a real verdict of zero.
    llm_key = "" if score is None else e(str(score))
    return (
        f'<details class="job" id="j:{e(job.get("job_id"))}" data-hay="{e(hay)}" '
        f'data-posted="{_epoch(job.get("posted_at"))}" data-llm="{llm_key}"'
        f'{" data-declined" if reason == DECLINED_BY_USER else ""}'
        # A cluster sibling, by the field that marks one: its skip_reason is the
        # representative's, so it cannot say "duplicate" on its own.
        f'{" data-dup" if job.get("cluster_representative") else ""}>'
        "<summary>"
        f'<span class="job-i">{rank}</span>'
        f'<span class="job-t">{e(title)}{sub_html}</span>'
        f'<span class="job-c">{e(company)}</span>'
        f'<span class="job-p">{e(local_time(job.get("posted_at")))}</span>'
        f'<span class="job-l">{e(where)}</span>'
        f'<span class="job-s{" hit" if shortlisted else ""}">{num(score)}</span>'
        f'<span class="job-x">{_cross(job)}</span>'
        "</summary>"
        f'<div class="job-body">{body}</div></details>'
    )


def _accordion(key: str, label: str, jobs: list[dict], total: int,
               applied: bool = False, attention: bool = False,
               hide_declined: bool = False, hide_dupes: bool = False) -> str:
    """One section: a filter box, a sticky column header, a bounded scroll box.

    No pagination, unlike the last section, and deliberately: every row is already
    in the document, which is what `_STATE_SCRIPT` needs — a restored row at
    position 250 would not yet exist in a paginated list and would silently fail to
    reopen. The box bounds the *height*, not the DOM, and the DOM is no heavier than
    it was as a flat list.

    An empty section keeps the bare "Nothing yet." it has always had. A filter over
    no rows and a header over no data are both noise, and this is the page a
    first-time user sees before their first sweep finishes.
    """
    head = (
        f'<details class="acc" id="acc:{e(key)}"><summary>'
        f'<span>{e(label)}<span class="n">{num(total)}</span></span>'
        '</summary><div class="acc-body">'
    )
    if not jobs:
        return head + '<p class="empty">Nothing yet.</p></div></details>'

    rows = "".join(
        _job_entry(job, i, applied, attention) for i, job in enumerate(jobs, start=1)
    )
    capped = (
        f'<p class="empty">Showing the first {num(len(jobs))} of {num(total)}.</p>'
        if total > len(jobs) else ""
    )
    return (
        head
        + '<div class="filterable">'
        '<div class="toolbar">'
        '<input class="f-box" type="search" placeholder="Filter" '
        f'aria-label="Filter {e(label.split(" (")[0].lower())}" '
        f'aria-controls="rows:{e(key)}">'
        f'<select class="f-sort" aria-label="Sort {e(label.split(" (")[0].lower())}" '
        f'aria-controls="rows:{e(key)}">'
        '<option value="rank">Default order</option>'
        '<option value="posted">Newest posted</option>'
        '<option value="llm">Highest LLM score</option>'
        "</select>"
        + ('<label><input type="checkbox" class="f-declined"> Hide declined</label>'
           if hide_declined else "")
        + ('<label><input type="checkbox" class="f-dup"> Hide duplicates</label>'
           if hide_dupes else "")
        + '<span class="filter-note f-note"></span>'
        "</div>"
        f'<div class="scroll-y" id="rows:{e(key)}" tabindex="0" data-keep-scroll="1">'
        f"{_JOB_HEAD}{rows}"
        "</div></div>"
        f"{capped}</div></details>"
    )


def _brief(text: str, n: int = 240) -> str:
    t = " ".join(text.split())
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def _ads_section(ads: list[dict]) -> str:
    """LinkedIn ads that hire for the user's roles but link to no scrapable job.

    Same `<details>` shape and ids as the job sections, so `_STATE_SCRIPT` reopens
    them across the meta refresh; capped like them, never paginated.
    """
    shown = ads[:data.MAX_JOB_ROWS]
    head = (
        '<details class="acc" id="acc:ads"><summary>'
        f'<span>LinkedIn ads and posts<span class="n">{num(len(ads))}</span></span>'
        '</summary><div class="acc-body">'
    )
    if not shown:
        return head + '<p class="empty">Nothing yet.</p></div></details>'
    rows = "".join(
        f'<details class="job ad" id="ad:{e(ad["ad_id"])}"><summary>'
        f'<span class="job-t">{e(ad.get("role") or "")}</span> '
        f'<span class="job-sub">{e(ad.get("advertiser") or "")}'
        f'{" · " + e(ad["ran"]) if ad.get("ran") else ""}</span></summary>'
        f'<div class="job-body"><p>{e(_brief(ad.get("text") or ""))}</p>'
        f'<p><a href="{e(ad.get("url") or "")}" target="_blank" rel="noopener">View ad →</a>'
        + (f' · <a href="{e(ad["link"])}" target="_blank" rel="noopener">Ad link →</a>'
           if ad.get("link") else "")
        + "</p></div></details>"
        for ad in shown
    )
    capped = (f'<p class="empty">Showing the first {num(len(shown))} of {num(len(ads))}.</p>'
              if len(ads) > len(shown) else "")
    return (head + f'<div class="scroll-y" id="rows:ads" tabindex="0" data-keep-scroll="1">'
            f"{rows}</div>{capped}</div></details>")


def _tail_payload(rows: list[dict]) -> str:
    """The last section's jobs as compact JSON, rendered client-side.

    Data rather than markup, and this is the one section that earns it: JSON is
    several times denser than the equivalent table rows, which keeps a page holding
    thousands of them light enough to filter instantly. Since it began reading `jobs`
    rather than `matches` it holds the title-gate rejections too, which is thousands
    of rows on a real sweep where the other three are dozens. The three above it stay
    server-rendered markup — their bodies are the judge's prose, and `_STATE_SCRIPT`
    can only reopen a row that is already in the document.

    No LLM score key of any kind: everything here was dropped by a gate that costs
    nothing to run, so nothing read these descriptions, and a key holding 0 invites a
    renderer to print it as a verdict. The cross-encoder logit is the one score some
    of them have, and the rows that never reached it render an em dash.

    The renderer still prints an em dash in the LLM column, so all four sections
    carry the same six. That is not the same thing as printing 0: a dash says
    nothing read this, which is the fact — the same statement `num(None)` makes
    everywhere else on the page. What must not come back is the *key*.

    `r` and `j` are the two keys this section has and the four above it do not, and
    neither is a score. `r` is the two-word verdict — the one question this section
    could not answer, since thousands of its rows are title-gate rejections that were
    dropped for a reason nothing rendered. It comes from either of two columns
    depending on which half of the section a row is from: `matches.skip_reason` for the
    jobs the cutoff and the YoE gate dropped, `jobs.gate_reason` for the title gate's
    own three. Normalised here rather than in the loaders, because this is the one
    place both halves have already been concatenated. `j` is the job id, which the
    hand-recorded "I applied" button needs and nothing else on the row does.
    """
    payload = [
        {
            "t": r.get("title") or "",
            "c": r.get("board_token") or "",
            "l": r.get("location") or "",
            "r": data.short_reason(r.get("skip_reason") or r.get("gate_reason")),
            "x": "—" if r.get("rerank_score") is None else f"{float(r['rerank_score']):.2f}",
            "u": r.get("absolute_url") or "",
            "j": r.get("job_id") or "",
        }
        for r in rows
    ]
    # `</script>` inside a JSON string would close the block early; escaping the
    # slash keeps it valid JSON and inert as markup.
    return json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")


# The last section only. It does a job the other three do not — build rows from a
# JSON array and page them in on scroll — which is why it keeps its own ids and its
# own script. `_FILTER_SCRIPT` below serves the three server-rendered lists, and
# merging the two would mean one function that both re-renders an array and toggles
# existing DOM.
_SCRIPT = """
<script>
(function () {
  var el = document.getElementById("ov-tail-data");
  if (!el) return;
  var rows = JSON.parse(el.textContent);
  var body = document.getElementById("ov-rows");
  var note = document.getElementById("ov-note");
  var box = document.getElementById("ov-filter");
  var scroller = document.getElementById("ov-scroll");
  var PAGE = 200, shown = 0, view = rows;
  // The button's label, injected from `_TAIL_MARK_LABEL` rather than spelled here, so
  // the wording lives beside the action it carries.
  var MARK_LABEL = "__MARK_LABEL__";

  // Rank is stamped server-side so it survives filtering: row 4,102 stays row
  // 4,102 rather than becoming "the third result for nurse".
  for (var n = 0; n < rows.length; n++) rows[n].n = n + 1;

  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  function render(reset) {
    if (reset) { body.innerHTML = ""; shown = 0; scroller.scrollTop = 0; }
    var slice = view.slice(shown, shown + PAGE), html = "";
    for (var i = 0; i < slice.length; i++) {
      var r = slice[i];
      var title = r.u
        ? '<a href="' + esc(r.u) + '" target="_blank" rel="noopener">' + esc(r.t) + "</a>"
        : esc(r.t);
      // The LLM cell is a literal dash, not a value: nothing here was ever read by
      // a judge. The column exists so this section carries the same six as the
      // three above it; the payload deliberately has no key behind it.
      //
      // The trailing cell is the one outcome a user can record about a job the funnel
      // dropped — they applied to it themselves. Only when the row carries an id: the
      // command is addressed by job_id, so without one the button would copy a
      // command that cannot name anything, and an empty cell is the honest version.
      var act = r.j
        ? '<button type="button" class="job-mark" data-mark="applied" data-job="' +
          esc(r.j) + '">' + MARK_LABEL + "</button>"
        : "";
      html += "<tr><td class='rank-cell'>" + r.n + "</td><td class='wide'>" + title +
        "</td><td>" + esc(r.c) + "</td><td class='reason'>" + esc(r.r) +
        "</td><td>" + esc(r.l) +
        "</td><td class='numeric blank'>—</td><td class='numeric'>" + esc(r.x) +
        "</td><td class='act'>" + act + "</td></tr>";
    }
    body.insertAdjacentHTML("beforeend", html);
    shown += slice.length;
    note.textContent = shown.toLocaleString() + " of " + view.length.toLocaleString();
  }
  box.addEventListener("input", function () {
    var q = box.value.trim().toLowerCase();
    view = q
      ? rows.filter(function (r) {
          return (r.t + " " + r.c + " " + r.l).toLowerCase().indexOf(q) !== -1;
        })
      : rows;
    render(true);
  });
  scroller.addEventListener("scroll", function () {
    if (shown >= view.length) return;
    if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 200) {
      render(false);
    }
  });
  render(true);
})();
</script>
"""
# The one substitution this script needs. `_MARK_SCRIPT` does the same thing with `%`,
# which cannot be used here: the row-building code is full of string concatenation and
# a stray `%` would be a formatting error rather than a comment.
_SCRIPT = _SCRIPT.replace("__MARK_LABEL__", _TAIL_MARK_LABEL)


# One script for the three server-rendered lists, not three copies. Their rows are
# already in the DOM, so the whole filter is `hidden` over a haystack the server
# stamped, and the only thing it needs per section is a container to scope its
# lookups to. `.filterable` is that container — so a fourth filterable list is
# markup and no script at all.
#
# It also sorts. The stored sort is re-applied on load, and that has to happen BEFORE
# `_STATE_SCRIPT` restores each box's `scrollTop` — otherwise the restored offset
# lands on the default order's rows. The emission order in `build` (this script ahead
# of `_STATE_SCRIPT`) is what guarantees it, so that order is now load-bearing.
# Sorting moves the existing nodes, so open rows stay open and their ids still resolve.
_FILTER_SCRIPT = """
<script>
(function () {
  var SORT_KEY = "hs-overview-sort";
  function readSorts() {
    try { return JSON.parse(window.sessionStorage.getItem(SORT_KEY) || "{}") || {}; }
    catch (e) { return {}; }
  }
  function saveSort(id, value) {
    try {
      var all = readSorts();
      all[id] = value;
      window.sessionStorage.setItem(SORT_KEY, JSON.stringify(all));
    } catch (e) {}
  }

  var boxes = document.querySelectorAll(".filterable");
  for (var i = 0; i < boxes.length; i++) wire(boxes[i]);

  function wire(root) {
    var input = root.querySelector(".f-box");
    var note = root.querySelector(".f-note");
    var scroller = root.querySelector(".scroll-y");
    var picker = root.querySelector(".f-sort");
    if (!input || !scroller) return;
    var rows = scroller.querySelectorAll("details.job");
    var total = rows.length;
    var original = Array.prototype.slice.call(rows);

    // Descending on the row's numeric key, blanks last, ties in the server's order.
    // `rows` keeps document order from load, which the filter loop below does not
    // depend on, so it never needs refreshing after a sort.
    function sortBy(key) {
      var order = original;
      if (key === "posted" || key === "llm") {
        var attr = "data-" + key;
        order = original.map(function (row, idx) {
          var v = parseFloat(row.getAttribute(attr));
          return { row: row, idx: idx, v: isNaN(v) ? null : v };
        }).sort(function (a, b) {
          if (a.v === null && b.v === null) return a.idx - b.idx;
          if (a.v === null) return 1;
          if (b.v === null) return -1;
          return b.v - a.v || a.idx - b.idx;
        }).map(function (x) { return x.row; });
      }
      for (var k = 0; k < order.length; k++) scroller.appendChild(order[k]);
    }
    if (picker && scroller.id) {
      var stored = readSorts()[scroller.id];
      if (stored === "posted" || stored === "llm") {
        picker.value = stored;
        sortBy(stored);
      }
      picker.addEventListener("change", function () {
        sortBy(picker.value);
        scroller.scrollTop = 0;
        saveSort(scroller.id, picker.value);
      });
    }

    function paint(n) {
      if (!note) return;
      note.textContent = n === total
        ? total.toLocaleString() + " shown"
        : n.toLocaleString() + " of " + total.toLocaleString();
    }
    var hide = root.querySelector(".f-declined");
    var dup = root.querySelector(".f-dup");
    function apply() {
      // `data-hay` is lowercased server-side, so this is one `indexOf` per row per
      // keystroke with no allocation — 300 rows stay instant on a phone.
      var q = input.value.trim().toLowerCase(), n = 0;
      for (var j = 0; j < total; j++) {
        var row = rows[j];
        var hit = (!q || (row.getAttribute("data-hay") || "").indexOf(q) !== -1)
          && !(hide && hide.checked && row.hasAttribute("data-declined"))
          && !(dup && dup.checked && row.hasAttribute("data-dup"));
        // `hidden` rather than a class: it takes the row out of layout *and* out of
        // the accessibility tree, and a row the reader had open stays open while
        // hidden — clearing the filter brings it back expanded rather than reset.
        row.hidden = !hit;
        if (hit) n++;
      }
      scroller.scrollTop = 0;
      paint(n);
    }
    input.addEventListener("input", apply);
    paint(total);
    if (hide && scroller.id) {
      var hideKey = scroller.id + ":hide";
      if (readSorts()[hideKey]) { hide.checked = true; apply(); }
      hide.addEventListener("change", function () {
        apply();
        saveSort(hideKey, hide.checked);
      });
    }
    if (dup && scroller.id) {
      var dupKey = scroller.id + ":dup";
      if (readSorts()[dupKey]) { dup.checked = true; apply(); }
      dup.addEventListener("change", function () {
        apply();
        saveSort(dupKey, dup.checked);
      });
    }
  }
})();
</script>
"""


# The two hand-recorded outcomes. A `file://` document has no database and no socket, so
# the button cannot write the verdict — it copies the command that does, and the user
# pastes it into Claude. One delegated listener rather than a handler per row: a lifetime
# page can carry MAX_JOB_ROWS of each section, and this way the markup stays data.
#
# Every step is guarded. `navigator.clipboard` is missing or throws on a `file://` origin
# in some browsers (it is not reliably a secure context), `execCommand` is deprecated and
# may be gone, and if both fail the command is printed for the user to select — which is
# the one route that cannot fail. Same posture as _STATE_SCRIPT's guarded sessionStorage,
# and for the same reason: this page is opened as a local file, where the usual web
# platform guarantees do not all hold.
_MARK_SCRIPT = """
<script>
(function () {
  var LABELS = {};
  function copy(text) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text);
        return true;
      }
    } catch (e) { /* fall through */ }
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      // Off-screen rather than hidden: a display:none textarea cannot be selected.
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      if (ok) return true;
    } catch (e) { /* fall through */ }
    return false;
  }
  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest ? ev.target.closest(".job-mark") : null;
    if (!btn) return;
    var job = btn.getAttribute("data-job");
    var action = btn.getAttribute("data-mark");
    if (!job || !action) return;
    var text = "%(command)s " + action + " " + job;
    if (!LABELS[action]) LABELS[action] = btn.textContent;
    if (copy(text)) {
      btn.textContent = "Copied — paste into Claude";
      btn.classList.add("done");
      // Put the label back rather than leaving a button that lies about what it does.
      // A meta refresh mid-timer simply re-renders the original markup.
      window.setTimeout(function () {
        btn.textContent = LABELS[action];
        btn.classList.remove("done");
      }, 2500);
      return;
    }
    // Neither clipboard route worked. Show the command and select it, so copying is
    // still one keystroke away.
    var out = btn.parentNode.querySelector(".job-cmd");
    if (!out) {
      out = document.createElement("code");
      out.className = "job-cmd";
      btn.parentNode.appendChild(out);
    }
    out.textContent = text;
    try {
      var range = document.createRange();
      range.selectNodeContents(out);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    } catch (e) { /* the text is on the page either way */ }
  });
})();
</script>
""" % {"command": _MARK_COMMAND}


# Restores the reader's theme choice before the first paint, and is the one reason
# `document()` has a head hook at all. From the body tail this would paint the
# stylesheet's default and then swap it, on every one of the REFRESH_S reloads.
#
# `data-hs-js` is stamped first and unconditionally, because it only claims that script
# ran — the toggle works on the current page whether or not storage does, so a throwing
# `sessionStorage` must not leave the control hidden.
#
# `sessionStorage`, matching _STATE_SCRIPT below: reopening the file tomorrow should give
# the resting state, which here means following the operating system again. That is also
# what keeps a two-state toggle honest — one click opts the page out of
# `prefers-color-scheme`, and closing the browser is the way back in.
_THEME_HEAD = """<script>
(function () {
  var root = document.documentElement;
  root.setAttribute("data-hs-js", "1");
  var v;
  try { v = window.sessionStorage.getItem("hs-overview-theme"); }
  catch (e) { return; }
  if (v === "light" || v === "dark") root.setAttribute("data-theme", v);
})();
</script>
"""

# The visible label lives in two spans and CSS shows one of them; only what a stylesheet
# cannot reach is left to script. Rendered at every scope, since the page is the same
# markup fed different data.
_THEME_BUTTON = (
    '<button type="button" class="theme-toggle" id="hs-theme" aria-pressed="false">'
    '<span class="t-on">☾ Dark</span>'
    '<span class="t-off">☀ Light</span>'
    "</button>"
)

# Everything about the toggle a stylesheet cannot do: the attribute flip, the stored
# choice, and the two ARIA states. No label writing — see the CSS comment.
_THEME_SCRIPT = """
<script>
(function () {
  var TKEY = "hs-overview-theme";
  var root = document.documentElement;
  var btn = document.getElementById("hs-theme");
  if (!btn) return;

  function remember(value) {
    try { window.sessionStorage.setItem(TKEY, value); } catch (e) {}
  }
  // The attribute when one is stamped, the operating system otherwise. Reading the
  // attribute alone is not enough: with no stored choice the page is following
  // `prefers-color-scheme` and nothing on the element says which way that went.
  function effective() {
    var v = root.getAttribute("data-theme");
    if (v === "light" || v === "dark") return v;
    try { return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"; }
    catch (e) { return "light"; }
  }
  function sync() {
    var dark = effective() === "dark";
    btn.setAttribute("aria-pressed", dark ? "true" : "false");
    btn.setAttribute("aria-label",
      dark ? "Switch to the light theme" : "Switch to the dark theme");
  }
  btn.addEventListener("click", function () {
    var next = effective() === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    remember(next);
    sync();
  });
  // While the page is still following the operating system, a reader who flips their
  // system theme would otherwise be left with a button announcing the theme they are
  // already on. Once an explicit choice is stamped this does nothing.
  try {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    var onChange = function () { if (!root.getAttribute("data-theme")) sync(); };
    if (mq.addEventListener) mq.addEventListener("change", onChange);
    else if (mq.addListener) mq.addListener(onChange);
  } catch (e) {}
  sync();
})();
</script>
"""


# Every `<details>` on the page carries a stable id, and this puts the open ones back
# after a reload. Not a nicety: while a sweep is running the page meta-refreshes every
# REFRESH_S seconds, and without this it slams shut every accordion the reader had
# opened — including the job whose rationale they were halfway through. Under the old
# always-expanded layout a refresh cost only scroll position; collapsing by default is
# what makes losing the open set expensive.
#
# `sessionStorage` rather than `localStorage`: reopening the file tomorrow should give
# the resting state, not whatever was open during last night's sweep. Every access is
# guarded — a file:// origin can be opaque enough that touching storage throws, and a
# report must degrade rather than die.
_STATE_SCRIPT = """
<script>
(function () {
  var KEY = "hs-overview-open", SKEY = "hs-overview-scroll", store;
  try { store = window.sessionStorage; if (!store) return; } catch (e) { return; }

  function read(key, empty) {
    try { return JSON.parse(store.getItem(key) || empty); }
    catch (e) { return JSON.parse(empty); }
  }
  function write(key, value) {
    try { store.setItem(key, JSON.stringify(value)); } catch (e) {}
  }

  var open = read(KEY, "[]"), live = [];
  for (var i = 0; i < open.length; i++) {
    var el = document.getElementById(open[i]);
    if (el) { el.open = true; live.push(open[i]); }
  }
  // Prune ids that no longer resolve. A row leaves the page for good when it drops
  // out of MAX_JOB_ROWS or a later sweep moves it to another section, and its id
  // would otherwise sit in the set for the rest of the session. Safe against the
  // loop above: `toggle` fires asynchronously, so those events land after this write
  // and each finds its id already present, taking the `return` branch below.
  if (live.length !== open.length) write(KEY, live);

  // `toggle` does not bubble, so listen in the capture phase to catch every one.
  document.addEventListener("toggle", function (ev) {
    var el = ev.target;
    if (!el || el.tagName !== "DETAILS" || !el.id) return;
    var set = read(KEY, "[]"), at = set.indexOf(el.id);
    if (el.open && at === -1) set.push(el.id);
    else if (!el.open && at !== -1) set.splice(at, 1);
    else return;
    write(KEY, set);
  }, true);

  // Scroll position inside the bounded lists. The browser restores the *document's*
  // scroll across a meta refresh but never an `overflow: auto` div's, and the job
  // lists only became scroll boxes recently — so without this a reader 200 rows into
  // Jobs Filtered is snapped back to row 1 every REFRESH_S seconds. Restored after
  // the reopen loop above, for two independent reasons: an open row's body is
  // hundreds of pixels, so the box's scrollHeight is the all-closed one until the
  // reopen lands and a restored scrollTop would clamp low; and a box inside a closed
  // accordion has no layout box at all, so assigning scrollTop to it is silently
  // dropped. Setting `.open` takes effect synchronously — only `toggle` is async.
  //
  // Opt-in by attribute: the last section deliberately does not carry it, because
  // only its first page of rows exists on load and its own script zeroes the box a
  // moment later anyway.
  var tops = read(SKEY, "{}"), pending = null;
  function save(ev) {
    var box = ev.currentTarget;
    if (!box.id) return;
    // `scroll` fires per frame; `setItem` is a synchronous, disk-backed write.
    if (pending) clearTimeout(pending);
    pending = setTimeout(function () {
      var all = read(SKEY, "{}");
      all[box.id] = box.scrollTop;
      write(SKEY, all);
    }, 200);
  }
  var lists = document.querySelectorAll("[data-keep-scroll]");
  for (var k = 0; k < lists.length; k++) {
    if (lists[k].id && tops[lists[k].id]) lists[k].scrollTop = tops[lists[k].id];
    lists[k].addEventListener("scroll", save);
  }
})();
</script>
"""


def _stat(value: str, label: str, css: str = "", hint: str = "") -> str:
    """One tile. `hint` becomes a `title=` tooltip, for a label too long to print.

    The labels have to stay short: `.stats` is a `minmax(9rem, 1fr)` grid, `.stat-l`
    is `.68rem` uppercase with `.1em` tracking, and grid rows equalise — so one
    three-line label makes every tile in the row three lines tall.
    """
    tip = f' title="{e(hint)}"' if hint else ""
    return (
        f'<div class="stat{css}"{tip}><span class="stat-n">{value}</span>'
        f'<span class="stat-l">{e(label)}</span></div>'
    )


def _bar(bar: dict) -> str:
    """One stage: label and count, a track, and a one-line note.

    `role="progressbar"` with the numbers in `aria-valuetext`, so the bar reads
    without its colour. A waiting bar prints an em dash rather than `0 / 0`, which
    would claim the stage had counted to nothing; the applier switched off prints no
    track at all, because an empty one reads as zero progress rather than no stage.
    """
    state = bar["state"]
    done, total = bar["done"], bar["total"]
    # `count` lets a bar print a figure that is not its fill. The lifetime scraper
    # does: it prints unique jobs, and fills by companies checked.
    count = (
        e(bar["count"]) if bar.get("count")
        else f"{num(done)} / {num(total)} {e(bar['unit'])}" if total else "—"
    )
    track = ""
    if state != "off":
        segments = bar.get("segments")
        if segments:
            fills = "".join(
                f'<span class="bar-fill {kind}" style="width:{pct:.2f}%"></span>'
                for kind, pct in segments if pct > 0
            )
        else:
            fills = f'<span class="bar-fill solo" style="width:{bar["pct"]:.2f}%"></span>'
        text = f"{done:,} of {total:,} {bar['unit']}" if total else bar["note"]
        track = (
            f'<div class="bar-track" role="progressbar" aria-label="{e(bar["label"])}" '
            f'aria-valuemin="0" aria-valuemax="{total}" aria-valuenow="{done}" '
            f'aria-valuetext="{e(text)}">{fills}</div>'
        )
    return (
        f'<div class="bar is-{e(state)}" id="bar:{e(bar["key"])}">'
        f'<div class="bar-head"><span class="bar-l">{e(bar["label"])}</span>'
        f'<span class="bar-n">{count}</span></div>'
        f'{track}<span class="bar-note">{e(bar["note"])}</span></div>'
    )


def _progress_block(bars: list[dict]) -> str:
    """The three bars, or nothing for a run that predates them.

    No caption at either scope: the subtitle already names the run or says
    "Lifetime", and the live chip already says whether one is running.
    """
    if not bars:
        return ""
    return (
        '<section class="prog" aria-label="Progress">'
        + "".join(_bar(b) for b in bars) + "</section>"
    )


def build(snapshot: dict[str, Any], label: str | None = None) -> str:
    """Render the page. Pure — takes data, returns HTML, touches no disk.

    `label` is the sweep's stamp at run scope and the date at day scope, and is unused
    at lifetime scope — one parameter because it is one slot in the heading and the
    document title.

    The scope is read from `snapshot["scope"]` and falls back to the old
    `run_id is not None` test when the key is absent. That fallback is load-bearing
    rather than defensive: snapshots are built by hand in several tests, and without it
    every one of them would have to gain a key to keep rendering what it renders now.
    """
    counts = snapshot["counts"]
    scope = snapshot.get("scope") or (
        "run" if snapshot.get("run_id") is not None else "lifetime"
    )
    per_run = scope == "run"

    tiles = [
        _stat(num(counts["seen"]), "Jobs in scope",
              hint="Total jobs in the given location and time window"),
        _stat(num(counts["relevant"]), "Relevant jobs",
              hint="Cleared every free gate: keywords, title relevance, the "
                   "cross-encoder cutoff and the years-of-experience check"),
        _stat(num(counts["shortlisted"]), "Jobs shortlisted",
              " good" if counts["shortlisted"] else ""),
        _stat(num(counts["applied"]), "Jobs applied"),
    ]
    if per_run:
        # Elapsed while the sweep is live — `finished_at` is only written once the
        # pipeline's own run row lands — so the figure climbs with each refresh.
        tiles.append(_stat(
            duration(snapshot.get("started_at"), snapshot.get("finished_at")), "Took"
        ))
        if SHOW_COST:
            # `usage` is written once, when the matcher finalises. Mid-sweep this is
            # an em dash rather than $0.00: no measurement exists yet, and a printed
            # zero would claim the sweep was free.
            tiles.append(_stat(
                usd((snapshot.get("usage") or {}).get("cost_usd")), "Est. cost"
            ))
    elif scope == "day":
        # The two questions `Took` cannot answer about a day. `Sweeps` is the size of
        # the scope itself; the average covers only the sweeps that finished, because a
        # sweep in flight has no end to measure — so the two deliberately do not
        # multiply out to the day, and the tooltip says which ones were measured.
        measured = int(snapshot.get("measured") or 0)
        tiles.append(_stat(
            num(snapshot.get("sweeps")), "Sweeps",
            hint="Sweeps that ran on this day",
        ))
        tiles.append(_stat(
            humanise_seconds(snapshot.get("avg_seconds")), "Avg per sweep",
            hint=f"Mean wall-clock time of the {measured} sweep(s) that finished",
        ))

    heading = (f"Dashboard Run: {label}" if per_run and label
               else f"Dashboard Day: {label}" if scope == "day" and label
               else "Lifetime Dashboard")
    live_chip = ('<span class="chip live">running</span>' if snapshot["live"]
                 else '<span class="chip">stopped</span>' if snapshot.get("stopped")
                 else "")

    # The third accordion. Its rows are built by script rather than written out as
    # markup, but that is orthogonal to being collapsed: the script runs on load and
    # fills a `<tbody>` that happens to be inside a closed `<details>`, so the list is
    # ready the moment it opens. The scroll listener cannot misfire while it is shut
    # either — a hidden box is never scrolled.
    seen, seen_total = snapshot["seen"], snapshot["seen_total"]
    # `.get` because a snapshot built before this section existed has no such keys.
    attention = snapshot.get("attention") or []
    attention_total = snapshot.get("attention_total") or 0
    seen_html = ""
    if seen:
        seen_html = f"""
  <details class="acc" id="acc:seen"><summary><span>Total Jobs Seen<span class="n">{num(seen_total)}</span></span></summary>
  <div class="acc-body">
  <div class="toolbar">
    <input id="ov-filter" type="search" placeholder="Filter" aria-label="Filter jobs">
    <span class="filter-note" id="ov-note"></span>
  </div>
  <div class="scroll-y" id="ov-scroll" tabindex="0">
    <table>
      <thead><tr><th>#</th><th>Title</th><th>Company</th><th>Reason</th><th>Location</th><th>LLM</th><th>Cross</th><th class="act"></th></tr></thead>
      <tbody id="ov-rows"></tbody>
    </table>
  </div>
  <script type="application/json" id="ov-tail-data">{_tail_payload(seen)}</script>
  </div></details>"""

    body = f"""<div class="wrap">
  <h1>HireShire</h1>
  <p class="subtitle"><span>{e(heading)}</span>{live_chip}{_THEME_BUTTON}</p>
  {_progress_block(snapshot.get("progress") or [])}

  <div class="stats">{''.join(tiles)}</div>
  <p class="hint">In scope means matching your location and posted inside your time window. Click a section to open it, filter it if it is long, then click any job for the full reasoning behind its score.</p>

  {_accordion("applied", "Jobs Applied", snapshot["applied"], snapshot["applied_total"], applied=True)}
  {_accordion("attention", "Needs Attention", attention, attention_total, attention=True)}
  {_accordion("shortlisted", "Jobs Shortlisted (to be applied)", snapshot["shortlisted"], snapshot["shortlisted_total"])}
  {_accordion("filtered", "Jobs Filtered (yet to be scored or not picked)", snapshot["filtered"], snapshot["filtered_total"], hide_declined=True, hide_dupes=True)}
{seen_html}
{_ads_section(snapshot.get("ads") or [])}
</div>"""

    # The filter script is wired by class, so it covers however many of the three
    # rendered a list — but there is no point shipping it when none of them did.
    listed = bool(snapshot["applied"] or attention or snapshot["shortlisted"]
                  or snapshot["filtered"])
    # Four of the five sections carry buttons now, so the condition is every section
    # except Jobs Applied — the one where the outcome is already recorded. Jobs Filtered
    # and the tail hold jobs the funnel dropped, which the user may have applied to
    # anyway; leaving them out would omit the copying script from exactly the pages
    # whose buttons are the only ones on it.
    markable = bool(attention or snapshot["shortlisted"] or snapshot["filtered"] or seen)

    return document(
        f"{TITLE} — {label}" if label and scope != "lifetime" else TITLE,
        body + (_SCRIPT if seen else "") + (_FILTER_SCRIPT if listed else "")
        + (_MARK_SCRIPT if markable else "") + _STATE_SCRIPT + _THEME_SCRIPT,
        refresh_s=REFRESH_S if snapshot["live"] else None,
        extra_css=OVERVIEW_CSS,
        extra_head=_THEME_HEAD,
    )


def write(snapshot: dict[str, Any], path: Path, label: str | None = None) -> Path | None:
    """Write one overview file. Never raises — see `matching.write` for why."""
    try:
        html = build(snapshot, label)
    except Exception:  # noqa: BLE001
        logger.exception("Could not build the overview page for %s", label or "all sweeps")
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write %s: %s", path, exc)
        return None
    return path
