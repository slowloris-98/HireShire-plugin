from __future__ import annotations

import asyncio
import html
import logging
import random
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from pydantic import ValidationError

from hireshire.http_client import make_retry_decorator
from hireshire.models.job import ApplicationQuestion, Department, Job, Location, Office
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers.base import AbstractScraper
from hireshire.scrapers.exceptions import BoardBlockedError, SlugNotFoundError

logger = logging.getLogger(__name__)

BASE_URL = "https://boards-api.greenhouse.io/v1/boards"

# Greenhouse caps each IP at 500 requests per fixed one-minute window, 404s included,
# and sends no Retry-After (measured Dec 2026). A 429 closes the gate for every worker;
# one probe re-asks every PROBE_S until the window reopens, and after GIVE_UP_S of
# nothing but 429 the rest of the run's boards are deferred as blocked.
PROBE_S = 5.0
GIVE_UP_S = 300.0


def _parse_location(raw: dict | str) -> Location:
    if isinstance(raw, str):
        return Location(name=raw)
    return Location(name=raw.get("name", "") or "")


def _parse_departments(raw: list[dict]) -> list[Department]:
    result = []
    for d in raw:
        try:
            result.append(Department(id=d["id"], name=d["name"], parent_id=d.get("parent_id")))
        except (KeyError, ValidationError):
            pass
    return result


def _parse_offices(raw: list[dict]) -> list[Office]:
    result = []
    for o in raw:
        try:
            loc = o.get("location") or {}
            loc_name = loc if isinstance(loc, str) else loc.get("name")
            result.append(Office(id=o["id"], name=o["name"], location=loc_name))
        except (KeyError, ValidationError):
            pass
    return result


def _parse_questions(raw: list[dict]) -> list[ApplicationQuestion]:
    result = []
    for q in raw:
        try:
            result.append(ApplicationQuestion(
                label=q.get("label", ""),
                required=bool(q.get("required", False)),
                field_type=q.get("type", ""),
                values=[v["label"] for v in q.get("values", []) if "label" in v],
            ))
        except (KeyError, ValidationError):
            pass
    return result


def _parse_job(
    board_token: str,
    list_entry: dict,
    detail: Optional[dict],
    scraped_at: datetime,
    detail_required: bool = True,
) -> Optional[Job]:
    try:
        raw_content = list_entry.get("content") or (detail.get("content") if detail else None)
        # Greenhouse returns `content` entity-escaped (`&lt;p&gt;`), so strip_html's single
        # BeautifulSoup pass would decode the entities and leave the tags behind as visible
        # text -- 100% of stored descriptions carried markup, ~19% of their characters.
        # Unescaping first is what lets that pass see real markup and remove it. One pass is
        # the contract: measured over 120 postings on 10 boards, a second changes nothing,
        # and looping would risk decoding text that legitimately contains `&lt;`.
        content_html = html.unescape(raw_content) if raw_content else None
        questions = _parse_questions(detail.get("questions", [])) if detail else []

        return Job(
            source="greenhouse",
            board_token=board_token,
            job_id=str(list_entry["id"]),
            internal_job_id=str(list_entry.get("internal_job_id", "")) or None,
            title=list_entry["title"],
            location=_parse_location(list_entry.get("location") or {}),
            departments=_parse_departments(list_entry.get("departments", [])),
            offices=_parse_offices(list_entry.get("offices", [])),
            absolute_url=list_entry["absolute_url"],
            updated_at=list_entry["updated_at"],
            requisition_id=list_entry.get("requisition_id"),
            content_text=content_html,
            questions=questions,
            detail_fetch_failed=(detail is None and detail_required),
            scraped_at=scraped_at,
        )
    except (KeyError, ValidationError, AttributeError) as exc:
        logger.warning("Failed to parse job %s from %s: %s", list_entry.get("id"), board_token, exc)
        return None


class GreenhouseScraper(AbstractScraper):
    source = "greenhouse"

    def __init__(
        self,
        client: httpx.AsyncClient,
        limiter: RateLimiter,
        retry_attempts: int = 3,
        detail_concurrency: int = 4,
        detail_jitter_s: float = 0.3,
        fetch_questions: bool = True,
    ):
        self._client = client
        self._limiter = limiter
        self._retry = make_retry_decorator(retry_attempts)
        self._detail_concurrency = max(1, detail_concurrency)
        self._detail_jitter_s = max(0.0, detail_jitter_s)
        self._fetch_questions = fetch_questions
        self._window_open = asyncio.Event()
        self._window_open.set()
        self._probe_lock = asyncio.Lock()
        self._gave_up = False

    async def fetch_all(self, board_token: str) -> list[Job]:
        list_entries = await self._fetch_all_pages(board_token)
        if not list_entries:
            return []

        scraped_at = datetime.now(timezone.utc)

        # The list API (fetched with ?content=true) already includes job content, so
        # the per-job detail fetch only adds application questions. Skip it entirely
        # when questions aren't needed — one HTTP call per company instead of per job.
        if not self._fetch_questions:
            results = [
                _parse_job(board_token, entry, None, scraped_at, detail_required=False)
                for entry in list_entries
            ]
            return [j for j in results if j is not None]

        # Per-company cap so a big board can't fire hundreds of concurrent detail
        # fetches at once (matches the Workday/BambooHR fan-out throttle).
        detail_sem = asyncio.Semaphore(self._detail_concurrency)
        tasks = [self._fetch_detail_and_parse(board_token, entry, scraped_at, detail_sem) for entry in list_entries]
        results = await asyncio.gather(*tasks)
        return [j for j in results if j is not None]

    async def _fetch_all_pages(self, board_token: str) -> list[dict]:
        url = f"{BASE_URL}/{board_token}/jobs?content=true"
        jobs: list[dict] = []

        # Greenhouse uses Link header (RFC-5988) for pagination
        while url:
            try:
                response = await self._get(url)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    raise SlugNotFoundError("greenhouse", board_token) from exc
                raise

            data = response.json()
            jobs.extend(data.get("jobs", []))

            # Follow next page link if present
            url = _parse_next_link(response.headers.get("link", ""))

        return jobs

    async def _fetch_detail_and_parse(
        self, board_token: str, list_entry: dict, scraped_at: datetime, detail_sem: asyncio.Semaphore
    ) -> Optional[Job]:
        job_id = list_entry["id"]
        detail = None
        try:
            async with detail_sem:
                if self._detail_jitter_s:
                    await asyncio.sleep(random.uniform(0, self._detail_jitter_s))
                response = await self._get(f"{BASE_URL}/{board_token}/jobs/{job_id}?questions=true")
                detail = response.json()
        except Exception as exc:
            logger.warning("Detail fetch failed for job %s/%s: %s", board_token, job_id, exc)

        return _parse_job(board_token, list_entry, detail, scraped_at)

    async def _get(self, url: str) -> httpx.Response:
        @self._retry
        async def _do_get():
            async with self._limiter:
                response = await self._client.get(url)
            # A 429 is returned, not raised: retrying it inside the closed window is waste.
            if response.status_code != 429:
                response.raise_for_status()
            return response

        while True:
            if self._gave_up:
                token = url[len(BASE_URL) + 1:].split("/")[0]
                raise BoardBlockedError("greenhouse", token, 429)
            await self._window_open.wait()
            response = await _do_get()
            if response.status_code != 429:
                return response
            await self._wait_for_window(url)

    async def _wait_for_window(self, url: str) -> None:
        self._window_open.clear()
        async with self._probe_lock:
            if self._window_open.is_set() or self._gave_up:
                return  # another worker already waited it out
            logger.info("Greenhouse rate limit reached; waiting for the window to reopen")
            start = time.monotonic()
            while time.monotonic() - start < GIVE_UP_S:
                await asyncio.sleep(PROBE_S)
                try:
                    async with self._limiter:
                        status = (await self._client.get(url)).status_code
                except httpx.HTTPError:
                    continue
                if status != 429:
                    logger.info("Greenhouse rate limit window reopened after %.0fs", time.monotonic() - start)
                    self._window_open.set()
                    return
            logger.warning("Greenhouse still rate limited after %.0fs; deferring its remaining "
                           "boards to the next sweep", GIVE_UP_S)
            self._gave_up = True
            self._window_open.set()


def _parse_next_link(link_header: str) -> Optional[str]:
    """Parse RFC-5988 Link header, return URL for rel="next" or None."""
    if not link_header:
        return None
    for part in link_header.split(","):
        parts = [p.strip() for p in part.split(";")]
        if len(parts) == 2 and parts[1] == 'rel="next"':
            return parts[0].strip("<>")
    return None
