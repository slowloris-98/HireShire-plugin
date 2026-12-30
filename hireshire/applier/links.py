"""Apply to one job from nothing but its link: `jobs_cli.py apply-link --url <link>`.

The link goes through the sweep's own `run_apply_worker`, so the voice, facts, sign-ins,
resume rules and the no-second-application rule are the ones every other job gets. What
is here is only what a link lacks: whether it names a posting already on record, and what
to call it when it does not. `docs/APPLY_LINK.md` is the contract with callers.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from hireshire import paths
from hireshire.applier import reasons, trace
from hireshire.applier.config import ApplierSettings, load_applier_config
from hireshire.matcher.resume import extract_resume_text
from hireshire.models.job import Job, Location
from hireshire.run_ids import RUN_ID_FMT, run_stamp
from hireshire.storage.db import Database, get_db

logger = logging.getLogger(__name__)

#: What a posting first seen through a link is filed under, before a hash of its address.
ID_PREFIX = "link-"
#: Its title until a session has read the page.
UNREAD_TITLE = "Job sent by link"

_TRACKING = re.compile(r"utm_.*|gh_src|lever-.*|ref|refid|src|source|trk|trackingid|fbclid|gclid")
#: Hosts where the employer is the first part of the path, not of the host name.
_SHARED_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com",
                 "workable.com", "gem.com", "rippling.com")
_GENERIC_LABELS = {"www", "jobs", "job", "careers", "career", "apply", "boards",
                   "job-boards", "eu", "us", "uk", "en", "hire", "work", "wd"}
#: Browser actions that could have pressed Submit.
_COULD_SUBMIT = {"browser_click", "browser_press_key", "browser_evaluate",
                 "browser_run_code_unsafe", "browser_run_code"}


@dataclass
class LinkRequest:
    """Rides on the queue item. The worker fills in the second half as it goes."""

    #: Nobody has read this posting, so the session picks the resume from `options`.
    unseen: bool = False
    do_not_apply: list[str] = field(default_factory=list)

    #: `(Resume, the path the session may upload)`, for an unseen posting.
    options: list[tuple[Any, str]] = field(default_factory=list)
    outcome: Any = None
    already: str | None = None
    failed: str | None = None
    resume: str | None = None
    session_id: int | None = None
    steps: list[dict] | None = None

    def may_have_submitted(self) -> bool:
        """Whether a session that died could have pressed Submit. Unknown counts as yes."""
        return self.steps is None or any(
            s.get("tool") in _COULD_SUBMIT or (s.get("input") or {}).get("submit")
            for s in self.steps)


def check_url(url: str) -> str:
    """The link, or a `ValueError` a person can read."""
    url = url.strip()
    try:
        parts = urlsplit(url)
        ok = parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
    except ValueError:
        ok = False
    if not ok or re.search(r"[\s\x00-\x1f]", url):
        raise ValueError("not a web link: it must start with http:// or https://")
    return url


def normalise(url: str) -> str:
    """One spelling per posting, for comparing only. Never open this one."""
    parts = urlsplit(url)
    query = sorted((k, v) for k, v in parse_qsl(parts.query)
                   if not _TRACKING.fullmatch(k.lower()))
    path = re.sub(r"/(apply|application)$", "", parts.path.rstrip("/"))
    # `#/job/123` is an address on some portals; `#apply` is only a place on the page.
    fragment = parts.fragment if "/" in parts.fragment else ""
    return "|".join(((parts.netloc or "").lower().removeprefix("www."), path,
                     urlencode(query), fragment))


def _tokens(url: str) -> set[str]:
    """Everything in a link that could be a posting's id."""
    parts = urlsplit(url)
    segments = [*re.split(r"[/&=?]", f"{parts.path}/{parts.query}/{parts.fragment}")]
    found = set(segments)
    for s in segments:
        found.update(s.split("_"))
        found.update(p for p in s.split("-") if p.isdigit())
    return {t for t in found if len(t) >= 5}


def same_posting(link: str, url: str, board_token: str, job_id: str) -> bool:
    """Whether a link and a posting on record are the same job."""
    if normalise(link) == normalise(url):
        return True
    if job_id.rsplit(":", 1)[-1] not in _tokens(link):
        return False
    # The same number at two employers is two jobs, so the site or the name must agree.
    company = board_token.split("|")[0].lower()
    return (urlsplit(link).netloc.lower() == urlsplit(url).netloc.lower()
            or bool(company) and company in link.lower())


def company_of(url: str) -> str:
    """The employer as the link names it. A guess: the session reports the real one."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.endswith(_SHARED_HOSTS):
        named = dict(parse_qsl(parts.query)).get("for")
        first = next((p for p in parts.path.split("/") if p), "")
        return (named or first or host).lower()
    labels = [p for p in host.split(".")[:-1] if p not in _GENERIC_LABELS]
    return labels[0] if labels else host


def is_settled(status: str | None, error: str | None) -> bool:
    """Whether an application was, or may have been, sent. Anything else can be retried."""
    return status == "submitted" or (
        reasons.short_label(status, error) == reasons.SUBMIT_UNCONFIRMED)


def already_sent(job: dict, records: list[dict]) -> dict | None:
    """The application on record that this job would repeat, or None.

    A link is compared with every one of them. A sweep's job needs only those sent by link:
    for the rest, its own key says it all.
    """
    url, link = job.get("job_url") or "", job.get("link")
    return next((
        r for r in records
        if is_settled(r["status"], r["error"])
        and (link or r["job_id"].startswith(ID_PREFIX))
        and ((r["board_token"], r["job_id"]) == (job.get("company") or "", job["job_id"])
             or same_posting(url, r["absolute_url"] or "", r["board_token"], r["job_id"])
             or same_posting(r["absolute_url"] or "", url, job.get("company") or "", job["job_id"]))
    ), None)


def find_posting(db: Database, url: str) -> dict | None:
    """The posting on record this link names, an already-sent one first."""
    found = [r for r in db.find_postings(_tokens(url))
             if same_posting(url, r["job_url"], r["company"], r["job_id"])]
    found.sort(key=lambda r: (not is_settled(r["apply_status"], r["apply_error"]),
                              r["job_id"].startswith(ID_PREFIX), not r["shortlisted"]))
    return found[0] if found else None


def _save(db: Database, job: dict, url: str) -> None:
    now = datetime.now(timezone.utc)
    db.insert_jobs(now.strftime(RUN_ID_FMT), [Job(
        source="link", board_token=job["company"], job_id=job["job_id"],
        title=job["title"] or UNREAD_TITLE, location=Location(name=job["location"]),
        absolute_url=url, updated_at=now, scraped_at=now)])  # type: ignore[arg-type]


async def _run(job: dict, settings: ApplierSettings, resume_text: str, db: Database) -> None:
    from hireshire.applier.worker import run_apply_worker

    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(job)
    queue.put_nowait(None)
    await run_apply_worker(queue, settings, resume_text, db=db, include_backlog=False,
                           run_dir=paths.make_run_dir(run_stamp()))


def apply_link(url: str, force: bool = False, db: Database | None = None) -> dict:
    """Apply to the job behind `url` and say what happened. Never raises."""
    reply: dict = {"result": "failed", "retryable": False, "reason": None, "title": None,
                   "company": None, "location": None, "resume": None, "screenshot": None,
                   "session_id": None, "url": url, "answers": []}
    try:
        url = reply["url"] = check_url(url)
        settings = load_applier_config(direct_portals=False).settings
        if not (settings.first_name and settings.email and settings.resume_path):
            raise ValueError("HireShire is not set up yet: run /hireshire:setup")
        resume_text = extract_resume_text(paths.resolve_data(settings.resume_path))

        db = db or get_db()
        known = find_posting(db, url)
        job = known or {"job_id": ID_PREFIX + hashlib.sha1(normalise(url).encode()).hexdigest()[:12],
                        "company": company_of(url), "title": "", "location": "",
                        "job_url": url}
        # One sent before is still unseen: no sweep has read it, whatever the last try did.
        unseen = job["job_id"].startswith(ID_PREFIX)
        if job["title"] == UNREAD_TITLE:
            job["title"] = ""
        reply.update(company=job["company"].split("|")[0], title=job["title"] or None,
                     location=job["location"] or None)

        listed = [] if force else settings.exclude_companies
        names = {job["company"].lower(), job["company"].split("|")[0].lower(), company_of(url)}
        if names & {c.strip().lower() for c in listed}:
            return {**reply, "result": "do_not_apply", "reason": reasons.DO_NOT_APPLY}

        if known is None:
            _save(db, job, url)
        # The user chose this job, so the sweep's own limits on what to try do not apply.
        settings = settings.model_copy(update={
            "exclude_companies": [], "location_filter": [], "max_per_company": 0})
        link = LinkRequest(unseen=unseen, do_not_apply=listed)
        asyncio.run(_run({**job, "link": link}, settings, resume_text, db))
    except Exception as exc:  # noqa: BLE001 - the caller is a program; it gets the reason
        logger.exception("Could not apply to %s", url)
        return {**reply, "reason": f"{exc}" or type(exc).__name__}

    outcome = link.outcome
    reply.update(resume=link.resume, session_id=link.session_id,
                 answers=trace.answers(link.steps or []))
    if link.already:
        return {**reply, "result": "already_applied", "reason": link.already}
    if outcome is None:
        return {**reply, "retryable": link.failed is not None,
                "reason": link.failed or "the session could not be run; see the log above"}
    if unseen:
        job.update(title=outcome.title or job["title"],
                   location=outcome.location or job["location"])
        try:
            _save(db, job, job["job_url"])
        except Exception:  # noqa: BLE001 - the application is already recorded
            logger.warning("Could not save the posting's own title", exc_info=True)
        reply.update(title=job["title"] or None, location=job["location"] or None,
                     company=outcome.company or reply["company"])
    reply.update(reason=outcome.error or "it stopped without saying why",
                 screenshot=outcome.screenshot)
    if outcome.status == "submitted":
        return {**reply, "result": "submitted", "reason": None}
    if outcome.error == reasons.DO_NOT_APPLY:
        return {**reply, "result": "do_not_apply"}
    return {**reply, "result": "needs_attention"}
