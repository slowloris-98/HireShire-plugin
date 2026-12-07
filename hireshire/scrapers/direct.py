"""Direct career portals — one scraper, one handler per company.

Amazon, Apple, Applied Materials, Google, Intuit, Lumen, Meta, Microsoft, Qualcomm
and Rivian run their own portals rather than a multi-tenant ATS, so there is no slug list: `config/direct_companies.json`
holds the fixed set of company names, and each maps to a handler module in
`handlers/`.

Modelling them as ONE platform (`source="direct"`, `board_token=<company>`)
rather than ten keeps the DB rows identical to those the old `/scrape-direct`
skill wrote, so `seen_jobs` dedupe carries across the migration.

Every one of them is plain HTTP — no browser, no Claude session. Microsoft and
Meta were once thought to need a browser, and neither does: Microsoft's 403
("Not authorized for PCSX") comes from `/api/apply/v2/jobs` only, and Meta's
400 goes away once a request carries browser fetch metadata. Lumen, Qualcomm and
Applied Materials are Eightfold tenants like Microsoft and share its walk (`handlers/eightfold.py`);
every further Eightfold tenant is a row in `config/eightfold_tenants.json`, bound to
that same walk with no module of its own. Rivian is a Jibe board. Avature employers are
rows in `config/avature_tenants.json`, read by `handlers/avature.py`. See each handler.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

import httpx

from hireshire.direct.scope import Scope
from hireshire.http_client import make_retry_decorator
from hireshire.models.job import Job
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers.base import AbstractScraper
from hireshire.scrapers.handlers import (
    amazon, apple, appliedmaterials, avature, eightfold, google, intuit, lumen, meta, microsoft,
    qualcomm, rivian,
)

logger = logging.getLogger(__name__)

SOURCE = "direct"

_HANDLERS = {
    amazon.TOKEN: amazon,
    apple.TOKEN: apple,
    google.TOKEN: google,
    intuit.TOKEN: intuit,
    meta.TOKEN: meta,
    microsoft.TOKEN: microsoft,
    lumen.TOKEN: lumen,
    qualcomm.TOKEN: qualcomm,
    rivian.TOKEN: rivian,
    appliedmaterials.TOKEN: appliedmaterials,
}
# Every other Eightfold tenant is a row in config/eightfold_tenants.json. A module
# above wins on a token clash: it is the one carrying notes about that tenant.
_HANDLERS.update({t: h for t, h in eightfold.handlers_from_file().items() if t not in _HANDLERS})
# Avature portals are rows in config/avature_tenants.json; earlier entries win a clash.
_HANDLERS.update({t: h for t, h in avature.handlers_from_file().items() if t not in _HANDLERS})

# These portals soft-block non-browser user agents, so present a browser one
# (same approach as workday.py / bamboohr.py).
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class DirectScraper(AbstractScraper):
    source = SOURCE

    def __init__(
        self,
        client: httpx.AsyncClient,
        limiter: RateLimiter,
        retry_attempts: int = 3,
        max_pages: int = 5,
        cutoff: Optional[datetime] = None,
        scope: Optional[Scope] = None,
    ):
        self._client = client
        self._limiter = limiter
        self._retry = make_retry_decorator(retry_attempts)
        self.max_pages = max(1, max_pages)
        self.cutoff = cutoff
        # Which countries each portal's list is searched for. None = unscoped,
        # which is also what a caller that never lists (the funnel's detail fetcher)
        # gets.
        self.scope = scope
        if scope is not None:
            self._log_scope(scope)

    @staticmethod
    def _log_scope(scope: Scope) -> None:
        if scope.unresolved:
            logger.warning(
                "Direct portals search everywhere: no country known for location %s",
                ", ".join(repr(t) for t in scope.unresolved),
            )
        for token, handler in _HANDLERS.items():
            if handler.SCOPE_COLUMN is None:
                # The portal is read unscoped (Meta returns its whole board in one
                # response; Rivian's country facet answers 0 for an unknown
                # value), so the scraper's location filter narrows afterwards.
                logger.info("Direct portal %s searches: everywhere (filtered after fetch)",
                            token)
                continue
            logger.info("Direct portal %s searches: %s", token,
                        scope.describe(handler.SCOPE_COLUMN))

    async def fetch_all(self, board_token: str) -> list[Job]:
        handler = _HANDLERS.get(board_token)
        if handler is None:
            # Unknown company in direct_companies.json. Deliberately NOT
            # SlugNotFoundError — see the note on that in fetch_detail below.
            logger.warning("No direct handler for '%s' — skipping", board_token)
            return []
        return await handler.fetch_list(self, board_token)

    async def fetch_detail(self, job: Job) -> Job:
        """Hydrate a list-only job. Called by the matcher funnel.

        Apple's and Amazon's handlers have no fetch_detail: their list payloads
        already carry the description, so those jobs never reach here empty.
        """
        handler = _HANDLERS.get(job.board_token)
        fetch = getattr(handler, "fetch_detail", None) if handler else None
        if fetch is None:
            return job
        return await fetch(self, job)

    async def get(self, url: str, headers: Optional[dict] = None) -> httpx.Response:
        """Shared fetch with retry + rate limiting.

        The retry decorator wraps limiter acquisition so `request_timeout_s`
        measures network time only, never queue wait — same ordering as every
        other scraper's `_get`.

        NOTE: this never maps a 404 to SlugNotFoundError. A single-tenant portal has
        no "wrong slug", so that exception would file a layout change or an outage
        under "no board for this slug" and send whoever reads the run looking for a
        typo in a token that cannot be wrong. Failures propagate as ordinary HTTP
        errors, which is the honest status; either way the portal is tried again
        next run.
        """
        merged = {**_HEADERS, **(headers or {})}

        @self._retry
        async def _do_get():
            async with self._limiter:
                response = await self._client.get(url, headers=merged)
                response.raise_for_status()
                return response

        return await _do_get()

    async def post(self, url: str, data: dict, headers: Optional[dict] = None) -> httpx.Response:
        """`get`'s twin for a form POST (Meta's GraphQL search). Same retry and
        rate limiting, and the same refusal to map anything to SlugNotFoundError."""
        merged = {**_HEADERS, **(headers or {})}

        @self._retry
        async def _do_post():
            async with self._limiter:
                response = await self._client.post(url, data=data, headers=merged)
                response.raise_for_status()
                return response

        return await _do_post()
