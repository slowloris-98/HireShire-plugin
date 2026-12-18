"""Rippling ATS job boards (ats.rippling.com/<slug>/jobs).

Measured against live boards; each fact shapes the code:

- The list is a public JSON array, one unpaged GET; an unknown slug is a 404.
- The list repeats a job once per location (same `uuid`, one `workLocation` each),
  so rows are merged by uuid and their locations joined, as Oracle's are.
- The list carries no description and no date, so this is a list->detail board:
  `fetch_detail` reads `.../jobs/<uuid>`, whose `description` is a dict of HTML
  sections and whose `createdOn` is the posting time. Until then `updated_at` is the
  scrape time, as for Pinpoint.
- Job ids are UUIDs, unique across employers, so they need no namespace.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from pydantic import ValidationError

from hireshire.http_client import make_retry_decorator
from hireshire.models.job import Department, Job, Location
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers.base import AbstractScraper
from hireshire.scrapers.exceptions import SlugNotFoundError

logger = logging.getLogger(__name__)

SOURCE = "rippling"
_API = "https://api.rippling.com/platform/api/ats/v1/board"


def board_url(board_token: str) -> str:
    return f"{_API}/{board_token}/jobs"


def _label(value) -> str:
    return (value.get("label") or "").strip() if isinstance(value, dict) else ""


def parse_jobs(board_token: str, entries: list, scraped_at: datetime) -> list[Job]:
    """One Job per uuid, its locations merged across the list's repeated rows."""
    rows: dict[str, dict] = {}
    places: dict[str, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("uuid"):
            continue
        uuid = entry["uuid"]
        rows.setdefault(uuid, entry)
        place = _label(entry.get("workLocation"))
        if place and place not in places.setdefault(uuid, []):
            places[uuid].append(place)

    jobs: list[Job] = []
    for uuid, entry in rows.items():
        try:
            department = _label(entry.get("department"))
            jobs.append(Job(
                source=SOURCE,
                board_token=board_token,
                job_id=uuid,
                title=entry["name"].strip(),
                location=Location(name=" | ".join(places.get(uuid, [])) or "N/A"),
                departments=[Department(id=0, name=department)] if department else [],
                absolute_url=entry.get("url") or f"https://ats.rippling.com/{board_token}/jobs/{uuid}",
                updated_at=scraped_at,
                scraped_at=scraped_at,
            ))
        except (KeyError, ValidationError, TypeError, AttributeError) as exc:
            logger.warning("Failed to parse Rippling job %s from %s: %s", uuid, board_token, exc)
    return jobs


def _created(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value)).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


class RipplingScraper(AbstractScraper):
    source = SOURCE

    def __init__(
        self,
        client: httpx.AsyncClient,
        limiter: RateLimiter,
        retry_attempts: int = 3,
    ):
        self._client = client
        self._limiter = limiter
        self._retry = make_retry_decorator(retry_attempts)

    async def fetch_all(self, board_token: str) -> list[Job]:
        scraped_at = datetime.now(timezone.utc)
        try:
            response = await self._get(board_url(board_token))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise SlugNotFoundError(SOURCE, board_token) from exc
            raise
        data = response.json()
        return parse_jobs(board_token, data, scraped_at) if isinstance(data, list) else []

    async def fetch_detail(self, job: Job) -> Job:
        """Fill the description and the exact posting time. Any failure returns the
        job with `detail_fetch_failed=True`, never raises."""
        try:
            item = (await self._get(f"{board_url(job.board_token)}/{job.job_id}")).json()
            sections = item.get("description") or {}
            # `role` first: `company` is boilerplate, and the reranker reads from the top.
            ordered = sorted(sections.items(), key=lambda kv: kv[0] != "role")
            html = "\n".join(v for _, v in ordered if isinstance(v, str) and v)
            if not html:
                raise ValueError("job detail carried no description")
        except Exception as exc:
            logger.warning("Detail hydrate failed for Rippling job %s/%s: %s",
                           job.board_token, job.job_id, exc)
            return job.model_validate({**job.model_dump(), "detail_fetch_failed": True})
        return job.model_validate({
            **job.model_dump(),
            "content_text": html,
            "updated_at": _created(item.get("createdOn")) or job.updated_at,
            "detail_fetch_failed": False,
        })

    async def _get(self, url: str) -> httpx.Response:
        @self._retry
        async def _do_get():
            async with self._limiter:
                response = await self._client.get(url)
                response.raise_for_status()
                return response

        return await _do_get()
