"""Rippling ATS boards: list parse, per-location merge, detail hydrate, rollout.

The fixtures are trimmed from real `api.rippling.com/.../board/esper/jobs` responses.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from hireshire import config as config_mod
from hireshire import paths
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers import rippling
from hireshire.scrapers.exceptions import SlugNotFoundError

UUID = "20b5eaf9-9c3c-4cdf-b4e7-00928a550492"
DIRECTOR = "713e5684-bdfa-4ea4-8b2d-b2c39d723a29"


def _row(uuid, name, place, dept="Engineering"):
    return {"uuid": uuid, "name": name, "department": {"id": dept, "label": dept},
            "url": f"https://ats.rippling.com/esper/jobs/{uuid}",
            "workLocation": {"id": place, "label": place}}


LIST = [
    _row(UUID, "Senior Software Development Engineer I", "Bengaluru, India"),
    _row(DIRECTOR, "Senior Director of Account Management ", "Bellevue, WA", "Sales"),
    _row(DIRECTOR, "Senior Director of Account Management ", "New York, NY", "Sales"),
]

DETAIL = {
    "uuid": UUID,
    "description": {"company": "<p>About Esper</p>", "role": "<p>Build device management.</p>"},
    "createdOn": "2026-12-02T03:18:38.335000-08:00",
}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _fetch(handler, slug="esper"):
    async def go():
        async with _client(handler) as client:
            return await rippling.RipplingScraper(client, RateLimiter(4, 0.0), 1).fetch_all(slug)
    return asyncio.run(go())


def _hydrate(job, handler):
    async def go():
        async with _client(handler) as client:
            return await rippling.RipplingScraper(client, RateLimiter(4, 0.0), 1).fetch_detail(job)
    return asyncio.run(go())


# --- The scraper --------------------------------------------------------------------


def test_the_list_parses_into_list_only_jobs():
    jobs = {j.job_id: j for j in _fetch(lambda r: httpx.Response(200, json=LIST))}
    job = jobs[UUID]
    assert job.source == "rippling" and job.board_token == "esper"
    assert job.title == "Senior Software Development Engineer I"
    assert job.location.name == "Bengaluru, India"
    assert [d.name for d in job.departments] == ["Engineering"]
    assert str(job.absolute_url) == f"https://ats.rippling.com/esper/jobs/{UUID}"
    assert job.content_text is None  # hydrated later, after the free gates


def test_a_job_listed_once_per_location_is_one_job_with_every_location():
    jobs = {j.job_id: j for j in _fetch(lambda r: httpx.Response(200, json=LIST))}
    assert len(jobs) == 2
    assert jobs[DIRECTOR].location.name == "Bellevue, WA | New York, NY"
    assert jobs[DIRECTOR].title == "Senior Director of Account Management"


def test_a_malformed_row_is_skipped_and_the_rest_kept():
    jobs = _fetch(lambda r: httpx.Response(200, json=[{"uuid": "x"}, "junk", LIST[0]]))
    assert [j.job_id for j in jobs] == [UUID]


def test_an_unknown_slug_is_slug_not_found():
    with pytest.raises(SlugNotFoundError):
        _fetch(lambda r: httpx.Response(404, json={"error_code": "RESOURCE_NOT_FOUND"}), slug="nope")


def test_detail_fills_the_description_role_first_and_the_posting_time():
    [job] = [j for j in _fetch(lambda r: httpx.Response(200, json=LIST)) if j.job_id == UUID]
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=DETAIL)

    hydrated = _hydrate(job, handler)
    assert seen == [f"https://api.rippling.com/platform/api/ats/v1/board/esper/jobs/{UUID}"]
    assert hydrated.content_text.index("Build device") < hydrated.content_text.index("About Esper")
    assert hydrated.updated_at.isoformat() == "2026-12-02T11:18:38.335000+00:00"
    assert not hydrated.detail_fetch_failed


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={**DETAIL, "description": {}}),
    httpx.Response(500, text="boom"),
])
def test_a_failed_detail_is_flagged_not_raised(response):
    [job] = [j for j in _fetch(lambda r: httpx.Response(200, json=LIST)) if j.job_id == UUID]
    hydrated = _hydrate(job, lambda r: response)
    assert hydrated.detail_fetch_failed and hydrated.content_text is None


# --- Rollout to existing installs ---------------------------------------------------


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    for board in ("greenhouse", "ashby", "lever", "gem", "direct", "pinpoint", "rippling"):
        (tmp_path / f"{board}_companies.json").write_text(json.dumps([f"{board}-co"]), encoding="utf-8")
    monkeypatch.setattr(paths, "SHIPPED_CONFIG", tmp_path)
    return tmp_path


def _load(tmp_path, platforms):
    yaml_path = tmp_path / "scraper.yaml"
    yaml_path.write_text(
        "settings:\n  enabled_platforms:\n" + "".join(f"    - {p}\n" for p in platforms),
        encoding="utf-8",
    )
    return config_mod.load_config(yaml_path)


PRE_RIPPLING = ["greenhouse", "ashby", "lever", "gem", "direct", "oracle", "pinpoint"]


def test_an_install_on_the_old_defaults_gains_rippling(shipped):
    cfg = _load(shipped, PRE_RIPPLING)
    assert cfg.settings.enabled_platforms[-1] == "rippling"
    assert [c.rippling_token for c in cfg.rippling_companies] == ["rippling-co"]


def test_an_install_that_trimmed_the_defaults_keeps_its_choice(shipped):
    cfg = _load(shipped, [p for p in PRE_RIPPLING if p != "lever"])
    assert "rippling" not in cfg.settings.enabled_platforms
    assert cfg.rippling_companies == []


def test_rippling_is_never_listed_twice(shipped):
    cfg = _load(shipped, [*PRE_RIPPLING, "rippling"])
    assert cfg.settings.enabled_platforms.count("rippling") == 1


def test_rippling_is_on_by_default_everywhere_it_is_declared():
    assert "rippling" in config_mod.ScraperSettings().enabled_platforms
    shipped_yaml = (paths.SHIPPED_CONFIG / "scraper.yaml").read_text(encoding="utf-8")
    assert "    - rippling\n" in shipped_yaml.replace("\r\n", "\n")
