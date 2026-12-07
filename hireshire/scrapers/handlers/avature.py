"""Avature career portals — one handler, one row per employer in `config/avature_tenants.json`.

Avature hosts each employer's portal under its own root, which may be a vanity
domain (`careers.tql.com/en_US/TQLexternalcareers`) or `<tenant>.avature.net/<path>`.
The path differs per employer, so `base` comes from `scripts/discover_avature.py`
and is never guessed: `/careers` answers 404 on Walmart, Target and Cisco.

Measured on Bloomberg and TQL:
- There is no JSON API. `SearchJobs/feed/` is RSS capped at 20 items that ignores
  `jobOffset`, so it cannot list a board.
- `SearchJobs/?jobOffset=N` is HTML with a page size fixed per portal (6 on TQL,
  12 on Bloomberg); `jobRecordsPerPage` cannot raise it. Each result is an
  `article.article--result` holding `a.link` (title, `JobDetail/<slug>/<id>`) and
  `.list-item-location`.
- Neither the list nor the detail page carries a posting date. So `updated_at` is
  the scrape time, as for Pinpoint and Meta, and the walk is bounded by a page cap
  rather than a cutoff, and the `(board_token, job_id)` key keeps a job from being
  scored twice. The list order is the portal's own (TQL's is not by date), so a
  board larger than the cap shows only its first pages.
- The list has no description. `fetch_detail` reads the largest
  `.article--details` block, and `detail_path` is the job's own URL so the funnel's
  detail fetcher needs no tenant list.

No scope column: the portal is read unscoped and `scraper.py`'s location gate
narrows afterwards, like Meta and Rivian.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import ValidationError

from hireshire import paths
from hireshire.direct import tenants
from hireshire.direct.locations import normalize_location
from hireshire.direct.staging import SOURCE, make_job_id
from hireshire.models.job import Job, Location

logger = logging.getLogger(__name__)

SCOPE_COLUMN = None
# Pages walked for each page of `direct_max_pages`, which is sized for the 20-job
# pages of Apple and Google; Avature pages hold 6-12.
PAGES_PER_UNIT = 4

_ID_RE = re.compile(r"/JobDetail/(?:[^/?#]+/)?(\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class Tenant:
    token: str
    label: str
    base: str   # portal root, no trailing slash

    def list_url(self, offset: int) -> str:
        return f"{self.base}/SearchJobs/?jobOffset={offset}"


def native_id(url: str) -> Optional[str]:
    """The job's numeric id: `JobDetail/<slug>/<id>`, `JobDetail/<id>` or `?jobId=<id>`."""
    if m := _ID_RE.search(url):
        return m.group(1)
    value = parse_qs(urlsplit(url).query).get("jobId", [""])[0]
    return value if value.isdigit() else None


def parse_rows(tenant: Tenant, html: str, scraped_at: datetime) -> list[Job]:
    """Every result row on a SearchJobs page that parses. Also the discovery gate."""
    out: list[Job] = []
    for row in BeautifulSoup(html, "lxml").select("article.article--result"):
        link = row.select_one("a.link[href*='JobDetail']") or row.select_one("a[href*='JobDetail']")
        if link is None:
            continue
        url = urljoin(tenant.base + "/", link["href"])
        job_native = native_id(url)
        if job_native is None:
            continue
        loc = row.select_one(".list-item-location")
        raw = loc.get_text(" ", strip=True) if loc else ""
        # The query is tracking (`?source=External+Career+Site`), not identity.
        clean = urlsplit(url)._replace(query="", fragment="").geturl()
        try:
            out.append(Job(
                source=SOURCE,
                board_token=tenant.token,
                job_id=make_job_id(tenant.token, job_native),
                title=link.get_text(" ", strip=True),
                location=Location(name=normalize_location(raw) or "N/A"),
                absolute_url=clean,
                updated_at=scraped_at,
                detail_path=clean,
                scraped_at=scraped_at,
            ))
        except ValidationError as exc:
            logger.warning("Failed to parse %s job %s: %s", tenant.label, job_native, exc)
    return out


async def fetch_list(tenant: Tenant, ctx) -> list[Job]:
    scraped_at = datetime.now(timezone.utc)
    out: list[Job] = []
    seen: set[str] = set()
    offset = 0
    for _ in range(ctx.max_pages * PAGES_PER_UNIT):
        response = await ctx.get(tenant.list_url(offset))
        rows = parse_rows(tenant, response.text, scraped_at)
        fresh = [j for j in rows if j.job_id not in seen]
        if not fresh:
            # The end of the board, or a portal that repeats its last page.
            break
        seen.update(j.job_id for j in fresh)
        out.extend(fresh)
        offset += len(rows)
    return out


def _description(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    blocks = soup.select(".article--details") or soup.select("main")
    return str(max(blocks, key=lambda b: len(b.get_text(" ", strip=True)))) if blocks else ""


async def fetch_detail(tenant: Tenant, ctx, job: Job) -> Job:
    try:
        response = await ctx.get(job.detail_path or str(job.absolute_url))
        html = _description(response.text)
        # Job.content_text strips the HTML; measure the text, not the markup.
        if len(BeautifulSoup(html, "lxml").get_text(" ", strip=True)) < 300:
            raise ValueError("job page yielded no usable description")
    except Exception as exc:
        logger.warning("Detail hydrate failed for %s job %s: %s", tenant.label, job.job_id, exc)
        return job.model_validate({**job.model_dump(), "detail_fetch_failed": True})

    return job.model_validate({
        **job.model_dump(),
        "content_text": html,
        "detail_fetch_failed": False,
    })


class TenantHandler:
    """One Avature portal, exposing what `scrapers/direct.py` calls on a module."""

    SCOPE_COLUMN = SCOPE_COLUMN

    def __init__(self, tenant: Tenant):
        self.tenant = tenant
        self.TOKEN = tenant.token

    async def fetch_list(self, ctx, token: str) -> list[Job]:
        return await fetch_list(self.tenant, ctx)

    async def fetch_detail(self, ctx, job: Job) -> Job:
        return await fetch_detail(self.tenant, ctx, job)


def handlers_from_file(path: Optional[Path] = None) -> dict[str, TenantHandler]:
    """A handler per row of the Avature file, keyed by token. Never raises."""
    path = path if path is not None else paths.SHIPPED_CONFIG / tenants.AVATURE_FILENAME
    return {
        e["token"]: TenantHandler(Tenant(token=e["token"], label=e["label"], base=e["base"]))
        for e in tenants.entries(path, tenants.AVATURE_FIELDS)
    }
