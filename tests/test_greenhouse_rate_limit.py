"""Greenhouse's 500-requests-a-minute quota, and the dead-slug list that saves it.

Greenhouse caps each IP at 500 requests per fixed minute, 404s included, with no
Retry-After. The scraper closes one gate on a 429, probes until the window reopens,
and defers the rest of the run as `blocked` after GIVE_UP_S. 404s are kept out of
the quota by a shipped dead list that only `discover_slugs.py --refresh-dead` writes.
"""
from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest

from hireshire import config as config_mod
from hireshire import paths
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers import greenhouse
from hireshire.scrapers.exceptions import BoardBlockedError

sys.path.insert(0, str(paths.ROOT / "scripts"))
import discover_slugs as ds  # noqa: E402

BOARD = {"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x.example/1",
                   "location": {"name": "Remote"}, "updated_at": "2026-12-18T00:00:00Z",
                   "content": "<p>Build things.</p>"}], "meta": {"total": 1}}


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    monkeypatch.setattr(greenhouse, "PROBE_S", 0.01)
    monkeypatch.setattr(greenhouse, "GIVE_UP_S", 0.2)


def _sweep(handler, slugs):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            scraper = greenhouse.GreenhouseScraper(client, RateLimiter(10, 0.0), 1, fetch_questions=False)

            async def one(slug):
                try:
                    return len(await scraper.fetch_all(slug))
                except BoardBlockedError:
                    return "blocked"
            return await asyncio.gather(*(one(s) for s in slugs))
    return asyncio.run(go())


def test_a_closed_window_is_waited_out_and_every_board_still_answers():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        # The first few requests use up the quota; the next window opens after them.
        return httpx.Response(429) if 3 <= calls["n"] < 12 else httpx.Response(200, json=BOARD)

    assert _sweep(handler, [f"co{i}" for i in range(20)]) == [1] * 20


def test_a_window_that_never_reopens_defers_the_rest_as_blocked():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(429)

    assert set(_sweep(handler, [f"co{i}" for i in range(5)])) == {"blocked"}
    assert len(seen) < 60, "after giving up, the rest of the run must fail fast, not keep asking"


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "SHIPPED_CONFIG", tmp_path)
    return tmp_path


def test_the_loader_skips_dead_greenhouse_slugs(shipped):
    (shipped / "greenhouse_companies.json").write_text(json.dumps(["alive", "gone"]), encoding="utf-8")
    (shipped / config_mod.GREENHOUSE_DEAD_FILENAME).write_text(json.dumps(["gone"]), encoding="utf-8")
    companies = config_mod._load_companies_from_jsons(
        None, shipped / "greenhouse_companies.json", None, None, None, None)
    assert [c.greenhouse_token for c in companies] == ["alive"]


def test_recompute_adds_404s_drops_comebacks_and_keeps_unknowns():
    current = {"comeback", "still-dead", "flaky-dead"}
    results = {"comeback": "alive", "still-dead": "not_found", "new-dead": "not_found",
               "flaky-dead": "unknown", "flaky-alive": "unknown", "fine": "alive"}
    assert ds.recompute_dead(current, results) == {"still-dead", "new-dead", "flaky-dead"}


def _refresh(shipped, monkeypatch, handler, slugs, dead):
    (shipped / "greenhouse_companies.json").write_text(json.dumps(slugs), encoding="utf-8")
    (shipped / config_mod.GREENHOUSE_DEAD_FILENAME).write_text(json.dumps(dead), encoding="utf-8")
    real = httpx.AsyncClient
    monkeypatch.setattr(ds, "build_client", lambda t: real(transport=httpx.MockTransport(handler)))
    status = asyncio.run(ds.refresh_dead(write=True))
    return status, json.loads((shipped / config_mod.GREENHOUSE_DEAD_FILENAME).read_text(encoding="utf-8"))


def test_refresh_rewrites_the_dead_list_from_a_fresh_check(shipped, monkeypatch):
    def handler(request):
        slug = request.url.path.split("/")[3]
        return httpx.Response(404) if slug.startswith("dead") else httpx.Response(200, json=BOARD)

    status, dead = _refresh(shipped, monkeypatch, handler,
                            ["alive", "back", "dead1", "dead2"], ["back", "dead1"])
    assert status == 0 and dead == ["dead1", "dead2"]


def test_refresh_refuses_to_write_when_most_slugs_404(shipped, monkeypatch):
    status, dead = _refresh(shipped, monkeypatch, lambda r: httpx.Response(404),
                            ["a", "b", "c"], ["a"])
    assert status == 1 and dead == ["a"], "an outage must not rewrite the list"
