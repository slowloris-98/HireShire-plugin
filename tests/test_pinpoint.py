"""Pinpoint job boards: the scraper's parsing, and how existing installs come to sweep it.

The fixture is trimmed from a real `zincwork.pinpointhq.com/postings.json` response.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from hireshire import config as config_mod
from hireshire import paths
from hireshire.rate_limit import RateLimiter
from hireshire.scrapers import pinpoint
from hireshire.scrapers.exceptions import SlugNotFoundError

POSTING = {
    "id": "518775",
    "title": "DevOps Engineer",
    "url": "https://zincwork.pinpointhq.com/en/postings/4a610951-54a7-4727-b267-d892faf53665",
    "path": "/en/postings/4a610951-54a7-4727-b267-d892faf53665",
    "description": "<div>Zinc's engineering team &amp; more.</div>",
    "key_responsibilities": "<ul><li>Run the platform</li></ul>",
    "key_responsibilities_header": "Key Responsibilities",
    "skills_knowledge_expertise": None,
    "benefits": "<div>24 days holiday</div>",
    "benefits_header": "What we offer",
    "deadline_at": None,
    "employment_type": "full_time",
    "workplace_type": "hybrid",
    "job": {"id": "577664", "requisition_id": "Zinc-0149",
            "department": {"id": "49142", "name": "Tech - Engineering "}},
    "location": {"id": "42938", "city": "London", "name": "Zinc - London ",
                 "province": "England", "postal_code": "EC2A 4EG"},
}

FAST_RETRY_ATTEMPTS = 1


def _fetch(handler, slug="zincwork"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            scraper = pinpoint.PinpointScraper(client, RateLimiter(4, 0.0), FAST_RETRY_ATTEMPTS)
            return await scraper.fetch_all(slug)
    return asyncio.run(go())


# --- The scraper --------------------------------------------------------------------


def test_a_posting_parses_with_its_sections_inline():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [POSTING]})

    [job] = _fetch(handler)
    assert seen == ["https://zincwork.pinpointhq.com/postings.json"]
    assert (job.source, job.board_token, job.job_id) == ("pinpoint", "zincwork", "518775")
    assert job.title == "DevOps Engineer"
    assert str(job.absolute_url) == POSTING["url"]
    assert job.location.name == "Zinc - London, London, England"
    assert [d.name for d in job.departments] == ["Tech - Engineering"]
    assert job.requisition_id == "Zinc-0149"
    # Every non-empty section, its header kept; the null one skipped.
    assert "engineering team" in job.content_text
    assert "Key Responsibilities" in job.content_text and "Run the platform" in job.content_text
    assert "24 days holiday" in job.content_text


def test_a_remote_posting_says_so_in_its_location():
    # `workplace_type` is the feed's only remote signal; the location gate reads the name.
    remote = {**POSTING, "workplace_type": "remote", "location": {"city": "London"}}
    [job] = _fetch(lambda r: httpx.Response(200, json={"data": [remote]}))
    assert job.location.name == "London, Remote"


def test_a_malformed_posting_is_skipped_and_the_rest_kept():
    broken = {k: v for k, v in POSTING.items() if k != "title"}
    jobs = _fetch(lambda r: httpx.Response(200, json={"data": [broken, POSTING, "junk"]}))
    assert [j.title for j in jobs] == ["DevOps Engineer"]


def test_an_empty_board_is_no_jobs():
    assert _fetch(lambda r: httpx.Response(200, json={"data": []})) == []


def test_an_unknown_slug_is_slug_not_found():
    with pytest.raises(SlugNotFoundError):
        _fetch(lambda r: httpx.Response(404, text="Not Found"), slug="nope")


# --- Rollout to existing installs ---------------------------------------------------


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    for board in ("greenhouse", "ashby", "lever", "gem", "direct", "pinpoint"):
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


def test_an_install_on_the_old_defaults_gains_pinpoint(shipped):
    cfg = _load(shipped, ["greenhouse", "ashby", "lever", "gem", "direct", "oracle"])
    assert "pinpoint" in cfg.settings.enabled_platforms
    assert [c.pinpoint_token for c in cfg.pinpoint_companies] == ["pinpoint-co"]


def test_an_install_from_before_gem_gains_every_board_since(shipped):
    cfg = _load(shipped, ["greenhouse", "ashby", "lever", "direct"])
    assert {"gem", "oracle", "pinpoint"} <= set(cfg.settings.enabled_platforms)


def test_an_install_that_trimmed_the_defaults_keeps_its_choice(shipped):
    cfg = _load(shipped, ["greenhouse", "ashby", "gem", "direct", "oracle"])
    assert "pinpoint" not in cfg.settings.enabled_platforms
    assert cfg.pinpoint_companies == []


def test_pinpoint_is_never_listed_twice(shipped):
    cfg = _load(shipped, ["greenhouse", "ashby", "lever", "gem", "direct", "oracle", "pinpoint"])
    assert cfg.settings.enabled_platforms.count("pinpoint") == 1


def test_pinpoint_is_on_by_default_everywhere_it_is_declared():
    assert "pinpoint" in config_mod.ScraperSettings().enabled_platforms
    shipped_yaml = (paths.SHIPPED_CONFIG / "scraper.yaml").read_text(encoding="utf-8")
    assert "    - pinpoint\n" in shipped_yaml.replace("\r\n", "\n")
