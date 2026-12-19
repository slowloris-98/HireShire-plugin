"""The age re-check after detail hydration, and keeping the real date in the DB.

A detail board's list may carry no date (Rippling) or only a day (Oracle), so the
scraper's age gate passes it on the scrape time; the real date arrives with the
description. No network.
"""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

from hireshire.models.job import Job
from hireshire.reporting.data import REASON_LABELS, SHORT_REASONS
from hireshire.storage.db import Database
from matcher import POSTED_TOO_OLD_REASON, _persist_hydrated_details, _split_too_old

RUN = "run-1"
NOW = datetime.now(timezone.utc)
CUTOFF = NOW - timedelta(hours=6)


def job(job_id, source="rippling", posted=NOW, scraped=NOW, failed=False, text="desc"):
    return Job(source=source, board_token="acme", job_id=job_id, title="Engineer",
               location={"name": "Remote"}, absolute_url="https://example.com/j",
               updated_at=posted, scraped_at=scraped, content_text=text,
               detail_fetch_failed=failed)


def test_an_old_hydrated_detail_job_is_a_posted_too_old_verdict():
    old = NOW - timedelta(days=58)
    jobs = [job("old", posted=old), job("fresh"), job("failed", posted=old, failed=True),
            job("ora", source="oracle", posted=old), job("gh", source="greenhouse", posted=old)]
    kept, dropped = _split_too_old(jobs, CUTOFF, RUN)
    assert [j.job_id for j in kept] == ["fresh", "failed", "gh"]
    assert {r.job_id for r in dropped} == {"old", "ora"}
    assert all(r.skip_reason == POSTED_TOO_OLD_REASON and r.skipped for r in dropped)


def test_no_window_means_no_recheck():
    jobs = [job("old", posted=NOW - timedelta(days=400))]
    assert _split_too_old(jobs, None, RUN) == (jobs, [])


def test_the_reason_has_both_labels():
    assert POSTED_TOO_OLD_REASON in REASON_LABELS and POSTED_TOO_OLD_REASON in SHORT_REASONS


def _stored(db_path, job_id):
    with sqlite3.connect(db_path) as c:
        return c.execute("SELECT updated_at FROM postings WHERE job_id=?", (job_id,)).fetchone()[0]


def test_a_hydrated_date_survives_a_dateless_rescrape(tmp_path):
    path = tmp_path / "t.db"
    db = Database(path)
    first = NOW - timedelta(hours=2)
    db.insert_jobs(RUN, [job("r1", posted=first, scraped=first, text=None)])
    created = NOW - timedelta(days=30)
    asyncio.run(_persist_hydrated_details(db, RUN, [job("r1", posted=created, scraped=first)]))
    assert _stored(path, "r1") == created.isoformat()
    # Next sweep: the list again knows no date, so updated_at == scraped_at.
    db.insert_jobs("run-2", [job("r1", posted=NOW, scraped=NOW, text=None)])
    assert _stored(path, "r1") == created.isoformat()


def test_a_dated_rescrape_still_overwrites(tmp_path):
    path = tmp_path / "t.db"
    db = Database(path)
    db.insert_jobs(RUN, [job("g1", source="greenhouse", posted=NOW - timedelta(days=2))])
    newer = NOW - timedelta(hours=1)
    db.insert_jobs("run-2", [job("g1", source="greenhouse", posted=newer)])
    assert _stored(path, "g1") == newer.isoformat()


# --- the boards whose detail now carries the date -------------------------------------

import httpx  # noqa: E402

from hireshire.rate_limit import RateLimiter  # noqa: E402
from hireshire.scrapers.bamboohr import BambooHRScraper  # noqa: E402
from hireshire.scrapers.base import end_of_day  # noqa: E402
from hireshire.scrapers.handlers import intuit  # noqa: E402
from hireshire.scrapers.workday import WorkdayScraper  # noqa: E402

END_OF_MAR_4 = datetime(2026, 3, 4, 23, 59, 59, tzinfo=timezone.utc)


def test_end_of_day_reads_a_date_as_its_last_second_capped_at_the_scrape():
    assert end_of_day("2026-03-04", NOW) == END_OF_MAR_4
    assert end_of_day("2026-03-04T08:00:00Z", NOW) == END_OF_MAR_4
    assert end_of_day(NOW.date().isoformat(), NOW) == NOW   # never after the scrape
    assert end_of_day(None, NOW) is None and end_of_day("soon", NOW) is None


def _hydrate(scraper_cls, j, payload):
    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            return await scraper_cls(client, RateLimiter(4, 0.0), 1).fetch_detail(j)
    return asyncio.run(go())


def test_bamboohr_detail_sets_the_real_posting_date():
    payload = {"result": {"jobOpening": {"description": "<p>Build things.</p>",
                                         "datePosted": "2026-03-04"}}}
    out = _hydrate(BambooHRScraper, job("1", source="bamboohr", text=None), payload)
    assert out.updated_at == END_OF_MAR_4 and not out.detail_fetch_failed


def test_workday_detail_sets_the_real_posting_date():
    j = job("2", source="workday", text=None).model_copy(update={
        "board_token": "acme|wd5|External", "detail_path": "/job/Remote/Engineer_R1"})
    payload = {"jobPostingInfo": {"jobDescription": "<p>Build things.</p>",
                                  "startDate": "2026-03-04"}}
    out = _hydrate(WorkdayScraper, j, payload)
    assert out.updated_at == END_OF_MAR_4 and not out.detail_fetch_failed


def test_a_detail_without_a_date_keeps_the_list_date():
    payload = {"result": {"jobOpening": {"description": "<p>Build things.</p>"}}}
    out = _hydrate(BambooHRScraper, job("3", source="bamboohr", posted=CUTOFF, text=None), payload)
    assert out.updated_at == CUTOFF


class _Page:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class _Ctx:
    def __init__(self, text):
        self._text = text

    async def get(self, url, **_):
        return _Page(self._text)


def test_intuit_detail_reads_json_ld_date_posted():
    html = ('<html><script type="application/ld+json">{"@type": "JobPosting", '
            '"datePosted": "2026-03-04"}</script><section class="job-description">'
            + "Build reliable things. " * 30 + "</section></html>")
    out = asyncio.run(intuit.fetch_detail(_Ctx(html), job("4", source="direct", text=None)))
    assert out.updated_at == END_OF_MAR_4 and not out.detail_fetch_failed


def test_a_list_only_resighting_keeps_the_hydrated_date(tmp_path):
    db = Database(tmp_path / "t.db")
    real = NOW - timedelta(days=40)
    db.insert_jobs(RUN, [job("wd", source="workday", posted=real, scraped=NOW - timedelta(hours=1))])
    # Next sweep: Workday's list says "Posted 30+ Days Ago" (approximate), no description.
    approx = NOW - timedelta(days=30)
    db.insert_jobs("run-2", [job("wd", source="workday", posted=approx, text=None)])
    stored = sqlite3.connect(tmp_path / "t.db").execute(
        "select updated_at from postings where job_id='wd'").fetchone()[0]
    assert stored == real.isoformat()
