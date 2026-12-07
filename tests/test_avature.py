"""Avature portals: the handler (`handlers/avature.py`) and its discovery tool.

The HTML below is trimmed from live pages (Bloomberg, TQL); see the handler's
docstring for what was measured.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import datetime, timezone

import httpx

from hireshire import config, paths
from hireshire.direct import tenants
from hireshire.scrapers import direct
from hireshire.scrapers.handlers import avature

sys.path.insert(0, str(paths.ROOT / "scripts"))

import discover_avature as da  # noqa: E402

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
BLOOMBERG = avature.Tenant("bloomberg-avature", "Bloomberg", "https://bloomberg.avature.net/careers")
TQL = avature.Tenant("tql", "TQL", "https://careers.tql.com/en_US/TQLexternalcareers")


def _row(href: str, title: str, location: str = "New York, New York, United States of America") -> str:
    return f"""
    <article class="article article--result"><div class="article__header"><h3>
      <a class="link" href="{href}"> {title} </a></h3>
      <div class="article__header__text__subtitle"><span class="list-item-location">{location}</span></div>
    </div><div class="article__footer"><a class="button" href="{href}">Apply</a></div></article>"""


def _page(*rows: str) -> str:
    return f"<html><title>Careers - Bloomberg</title><body><p>299 results</p>{''.join(rows)}</body></html>"


class _Response:
    def __init__(self, text: str):
        self.text = text


class _Ctx:
    def __init__(self, *pages: str, max_pages: int = 5):
        self._pages = list(pages)
        self.max_pages = max_pages
        self.urls: list[str] = []

    async def get(self, url, headers=None):
        self.urls.append(url)
        return _Response(self._pages.pop(0) if self._pages else _page())


# --- Parsing ----------------------------------------------------------------------


def test_a_result_row_becomes_a_namespaced_job_with_a_clean_url():
    page = _page(_row("https://careers.tql.com/en_US/TQLexternalcareers/JobDetail/"
                      "Cincinnati-Ohio-Sales-Representative/5278?source=External+Career+Site",
                      "Sales Representative", "Cincinnati, Ohio, USA"))
    [job] = avature.parse_rows(TQL, page, NOW)
    assert job.job_id == "direct:tql:5278"
    assert job.title == "Sales Representative"
    assert str(job.absolute_url).endswith("/JobDetail/Cincinnati-Ohio-Sales-Representative/5278")
    assert job.detail_path == str(job.absolute_url)
    assert "Cincinnati, Ohio" in job.location.name
    assert job.updated_at == NOW   # Avature shows no posting date


def test_the_native_id_is_read_from_every_url_shape():
    assert avature.native_id("https://x/careers/JobDetail/Some-Title/46494") == "46494"
    assert avature.native_id("https://x/careers/JobDetail/46494") == "46494"
    assert avature.native_id("https://x/en_US/p/ApplicationForm?jobId=20141&source=x") == "20141"
    assert avature.native_id("https://x/careers/SearchJobs") is None


def test_a_row_with_no_location_is_kept_as_unknown():
    page = _page('<article class="article article--result">'
                 '<a class="link" href="/careers/JobDetail/X/7">Role</a></article>')
    [job] = avature.parse_rows(BLOOMBERG, page, NOW)
    assert job.location.name == "N/A"
    assert str(job.absolute_url) == "https://bloomberg.avature.net/careers/JobDetail/X/7"


# --- The walk ---------------------------------------------------------------------


def test_the_walk_pages_by_offset_and_stops_on_an_empty_page():
    first = _page(*(_row(f"/careers/JobDetail/R/{i}", f"Role {i}") for i in range(12)))
    second = _page(_row("/careers/JobDetail/R/99", "Last"))
    ctx = _Ctx(first, second)
    jobs = asyncio.run(avature.fetch_list(BLOOMBERG, ctx))
    assert len(jobs) == 13
    assert ctx.urls == [
        "https://bloomberg.avature.net/careers/SearchJobs/?jobOffset=0",
        "https://bloomberg.avature.net/careers/SearchJobs/?jobOffset=12",
        "https://bloomberg.avature.net/careers/SearchJobs/?jobOffset=13",
    ]


def test_a_portal_that_repeats_its_last_page_ends_the_walk():
    page = _page(_row("/careers/JobDetail/R/1", "Role"))
    ctx = _Ctx(page, page, page)
    assert len(asyncio.run(avature.fetch_list(BLOOMBERG, ctx))) == 1
    assert len(ctx.urls) == 2


def test_the_walk_is_capped_by_the_page_budget():
    pages = [_page(_row(f"/careers/JobDetail/R/{i}", "Role")) for i in range(100)]
    ctx = _Ctx(*pages, max_pages=1)
    asyncio.run(avature.fetch_list(BLOOMBERG, ctx))
    assert len(ctx.urls) == avature.PAGES_PER_UNIT


# --- Detail -----------------------------------------------------------------------


def _job():
    return avature.parse_rows(BLOOMBERG, _page(_row("/careers/JobDetail/R/1", "Role")), NOW)[0]


def test_the_detail_takes_the_largest_details_block():
    body = "Build things. " * 40
    page = (f'<div class="article--details">Apply now</div>'
            f'<div class="article--details"><p>{body}</p></div>')
    job = asyncio.run(avature.fetch_detail(BLOOMBERG, _Ctx(page), _job()))
    assert not job.detail_fetch_failed
    assert "Build things." in job.content_text and "Apply now" not in job.content_text


def test_a_detail_page_with_no_description_is_marked_failed():
    job = asyncio.run(avature.fetch_detail(BLOOMBERG, _Ctx('<div class="article--details">Hi</div>'), _job()))
    assert job.detail_fetch_failed


# --- The tenant file and registration ----------------------------------------------


def test_rows_load_as_handlers_and_malformed_ones_are_skipped(tmp_path):
    path = tmp_path / tenants.AVATURE_FILENAME
    path.write_text(json.dumps([
        {"token": "tql", "label": "TQL", "base": "https://careers.tql.com/en_US/TQLexternalcareers"},
        {"token": "broken", "label": "No base"},
    ]), encoding="utf-8")
    handlers = avature.handlers_from_file(path)
    assert list(handlers) == ["tql"]
    assert handlers["tql"].tenant.base == "https://careers.tql.com/en_US/TQLexternalcareers"
    assert handlers["tql"].SCOPE_COLUMN is None


def test_the_shipped_file_is_well_formed_and_every_row_is_a_handler():
    raw = json.loads((paths.SHIPPED_CONFIG / tenants.AVATURE_FILENAME).read_text(encoding="utf-8"))
    rows = tenants.entries(paths.SHIPPED_CONFIG / tenants.AVATURE_FILENAME, tenants.AVATURE_FIELDS)
    assert len(rows) == len(raw)
    for row in rows:
        assert not row["base"].endswith("/")
        assert row["token"] in direct._HANDLERS


def test_avature_portals_ride_the_direct_board(tmp_path):
    (tmp_path / "direct_companies.json").write_text('["apple"]', encoding="utf-8")
    (tmp_path / tenants.AVATURE_FILENAME).write_text(json.dumps([
        {"token": "tql", "label": "TQL", "base": "https://careers.tql.com/x"},
        {"token": "apple", "label": "Clash", "base": "https://apple.avature.net/careers"},
    ]), encoding="utf-8")
    tokens = [c.direct_token for c in config._load_companies_from_jsons(
        None, None, None, None, None, tmp_path / "direct_companies.json")]
    assert tokens == ["apple", "tql"]


# --- Discovery --------------------------------------------------------------------


def test_the_portal_root_is_read_off_the_crawled_urls():
    lines = [json.dumps({"url": u}) for u in (
        "https://bloomberg.avature.net/careers/JobDetail/Role/46494",
        "https://bloomberg.avature.net/careers/SearchJobs/?jobOffset=12",
        "https://tql.avature.net/en_US/TQLexternalcareers/ApplicationForm?jobId=20141",
        "https://bloomberg.avature.net/",                  # not a portal page
    )] + ["not json"]
    found = da.candidates_from_cdx(lines)
    assert found == {"https://bloomberg.avature.net/careers": 2,
                     "https://tql.avature.net/en_US/TQLexternalcareers": 1}


def test_sandboxes_and_employee_boards_are_rejected():
    assert da.reject("https://sandboxbnc.avature.net/careers")
    assert da.reject("https://uatashfieldhealthcare.avature.net/careers")
    assert da.reject("https://bloomberg.avature.net/internalcareers")
    assert not da.reject("https://bloomberg.avature.net/careers")
    assert not da.reject("https://careers.tql.com/en_US/TQLexternalcareers")


def test_the_token_is_the_subdomain_or_the_vanity_domain_name():
    assert da.token_for("https://bloomberg.avature.net/careers") == "bloomberg"
    assert da.token_for("https://careers.tql.com/en_US/TQLexternalcareers") == "tql"


def test_tokens_are_unique_and_never_another_boards_slug():
    rows = [({"token": "bloomberg", "label": "B", "base": "https://bloomberg.avature.net/careers"}, 300),
            ({"token": "bloomberg", "label": "B", "base": "https://bloomberg.avature.net/students"}, 10),
            ({"token": "tql", "label": "T", "base": "https://careers.tql.com/p"}, 600),
            ({"token": "apple", "label": "A", "base": "https://apple.avature.net/careers"}, 5)]
    out = {r["base"]: r["token"] for r, _ in da.assign_tokens(rows, {"apple"}, {"bloomberg"})}
    assert out == {"https://bloomberg.avature.net/careers": "bloomberg-avature",
                   "https://bloomberg.avature.net/students": "bloomberg-avature-students",
                   "https://careers.tql.com/p": "tql",
                   "https://apple.avature.net/careers": "apple-careers"}   # `apple` is taken


def test_admission_follows_the_redirect_and_needs_a_parsed_job():
    listing = _page(_row("/en_US/TQLexternalcareers/JobDetail/R/5278", "Role"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "tql.avature.net":
            return httpx.Response(302, headers={"location": "https://careers.tql.com/en_US/TQLexternalcareers/SearchJobs/"})
        if request.url.host == "empty.avature.net":
            return httpx.Response(200, text=_page())
        if request.url.host == "gone.avature.net":
            return httpx.Response(404)
        return httpx.Response(200, text=listing)

    async def go(base):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await da.check(c, base, da.ds._retrying(1))

    kind, row, n = asyncio.run(go("https://tql.avature.net/en_US/TQLexternalcareers"))
    assert (kind, n) == ("admitted", 299)
    assert row == {"token": "tql", "label": "Careers - Bloomberg",
                   "base": "https://careers.tql.com/en_US/TQLexternalcareers"}
    assert asyncio.run(go("https://empty.avature.net/careers"))[0] == "empty"
    assert asyncio.run(go("https://gone.avature.net/careers"))[0] == "not_found"


def test_no_shipped_avature_token_is_another_boards_slug():
    shipped = {r["token"] for r in tenants.entries(
        paths.SHIPPED_CONFIG / tenants.AVATURE_FILENAME, tenants.AVATURE_FIELDS)}
    assert not shipped & da.de.other_board_slugs()


def test_nothing_in_the_tool_removes_a_portal():
    source = (paths.ROOT / "scripts" / "discover_avature.py").read_text(encoding="utf-8")
    assert "de.merge(" in source and "write_bytes(" not in source and "write_text(" not in source
    assert not re.search(r"\.(remove|discard|pop)\(", source)
