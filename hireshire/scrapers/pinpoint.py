"""Pinpoint job boards (<slug>.pinpointhq.com).

Each employer has its own subdomain, and `/postings.json` answers one GET with the
whole board as `{"data": [...]}` -- unpaged (`?page=2` returns the same rows), with the
description inline in four HTML sections, so like Gem there is no detail fetch. An
unknown subdomain answers a clean 404.

There is no publication date in the feed (only an optional `deadline_at`), so
`updated_at` is the scrape time; the store's `(board_token, job_id)` key is what stops a
posting being scored twice. The location carries city and region but no country.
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

_SECTIONS = ("description", "key_responsibilities", "skills_knowledge_expertise", "benefits")


def board_url(board_token: str) -> str:
    return f"https://{board_token}.pinpointhq.com/postings.json"


def _content(entry: dict) -> str:
    parts: list[str] = []
    for key in _SECTIONS:
        body = entry.get(key)
        if not body:
            continue
        header = entry.get(f"{key}_header")
        parts.append(f"<h3>{header}</h3>{body}" if header else body)
    return "\n".join(parts)


def _location_name(entry: dict) -> str:
    loc = entry.get("location") or {}
    names: list[str] = []
    for key in ("name", "city", "province"):
        value = (loc.get(key) or "").strip()
        if value and value not in names:
            names.append(value)
    # The location gate reads this string; `workplace_type` is the only remote signal.
    if entry.get("workplace_type") == "remote":
        names.append("Remote")
    return ", ".join(names)


def _parse_job(board_token: str, entry: dict, scraped_at: datetime) -> Optional[Job]:
    try:
        job = entry.get("job") or {}
        department = (job.get("department") or {}).get("name")
        return Job(
            source="pinpoint",
            board_token=board_token,
            job_id=str(entry["id"]),
            title=entry["title"],
            location=Location(name=_location_name(entry)),
            departments=[Department(id=0, name=department.strip())] if department else [],
            absolute_url=entry["url"],
            updated_at=scraped_at,
            requisition_id=job.get("requisition_id") or None,
            content_text=_content(entry) or None,
            scraped_at=scraped_at,
        )
    except (KeyError, ValidationError, TypeError, AttributeError) as exc:
        logger.warning("Failed to parse Pinpoint job %s from %s: %s", entry.get("id"), board_token, exc)
        return None


class PinpointScraper(AbstractScraper):
    source = "pinpoint"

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
                raise SlugNotFoundError("pinpoint", board_token) from exc
            raise

        data = response.json()
        entries = data.get("data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        jobs = [_parse_job(board_token, e, scraped_at) for e in entries if isinstance(e, dict)]
        return [j for j in jobs if j is not None]

    async def _get(self, url: str) -> httpx.Response:
        @self._retry
        async def _do_get():
            async with self._limiter:
                response = await self._client.get(url)
                response.raise_for_status()
                return response

        return await _do_get()
