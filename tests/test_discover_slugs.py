"""Tests for the Common Crawl slug refresh, a maintenance tool the engine never runs.

Two rules are what these pin. The refresh is **add only**: with no skip list, a
404 is a deferral, so removing a shipped slug would be the verdict `scraper.py`
refuses to make. And a slug is admitted only when its board answers with at least
one posting, because every shipped slug is a request on every sweep for every user
— a junk token from the crawl would cost that forever.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys

import httpx
import pytest
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_none

from hireshire import paths

sys.path.insert(0, str(paths.ROOT / "scripts"))

import discover_slugs as ds  # noqa: E402

GH, LEVER, ASHBY = ds.BOARDS["greenhouse"], ds.BOARDS["lever"], ds.BOARDS["ashby"]
GEM = ds.BOARDS["gem"]
PINPOINT = ds.BOARDS["pinpoint"]
RIPPLING = ds.BOARDS["rippling"]
WORKDAY, BAMBOO = ds.BOARDS["workday"], ds.BOARDS["bamboohr"]

# The real retry policy backs off for seconds; this one gives up at once.
FAST_RETRY = retry(
    retry=retry_if_exception(lambda e: isinstance(e, httpx.HTTPStatusError)),
    stop=stop_after_attempt(2), wait=wait_none(), reraise=True,
)


def _cdx(*urls: str) -> list[str]:
    return [json.dumps({"url": u}) for u in urls]


# --- Extraction -------------------------------------------------------------------


def test_the_slug_is_the_first_path_segment():
    lines = _cdx(
        "https://jobs.ashbyhq.com/wayve/1f0e-44",
        "https://jobs.ashbyhq.com/Wayve",
        "https://jobs.ashbyhq.com/clickhouse/",
        "https://jobs.ashbyhq.com/checkout.com/abc/application",
    )
    assert ds.slugs_from_cdx(ASHBY, lines) == {"wayve", "clickhouse", "checkout.com"}


def test_site_furniture_and_junk_are_not_slugs():
    lines = _cdx(
        "https://jobs.lever.co/robots.txt",
        "https://jobs.lever.co/favicon.ico",
        "https://jobs.lever.co/sitemap-3.xml",
        "https://jobs.lever.co/",
        "https://jobs.lever.co/_next/static/x.js",
        "https://jobs.lever.co/%20spaced%20out",
        "https://jobs.lever.co/zippi/abc",
    )
    assert ds.slugs_from_cdx(LEVER, lines) == {"zippi"}


def test_a_greenhouse_embed_names_its_board_in_for_and_never_in_token():
    # On embed/job_app, `token` is the JOB id; reading it would ship a number as a board.
    lines = _cdx(
        "https://boards.greenhouse.io/embed/job_board?for=flix&b=https://x",
        "https://boards.greenhouse.io/embed/job_app?for=monsterenergy&token=5123456",
        "https://boards.greenhouse.io/embed/job_app?token=987654",
    )
    assert ds.slugs_from_cdx(GH, lines) == {"flix", "monsterenergy"}


def test_the_eu_hosts_are_ignored_because_the_scraper_cannot_read_them():
    lines = _cdx(
        "https://job-boards.eu.greenhouse.io/someeu/jobs/1",
        "https://job-boards.greenhouse.io/someus/jobs/1",
    )
    assert ds.slugs_from_cdx(GH, lines) == {"someus"}
    assert ds.slug_from_url(LEVER, "https://jobs.eu.lever.co/euco") is None


def test_a_gem_slug_is_the_first_path_segment():
    lines = _cdx(
        "https://jobs.gem.com/cip/am9icG9zdDqhkGa9b2kAyABX5vKQFuuJ",
        "https://jobs.gem.com/bohler-",
        "https://jobs.gem.com/the-boring-company/",
        "https://jobs.ashbyhq.com/notgem",
    )
    assert ds.slugs_from_cdx(GEM, lines) == {"cip", "bohler-", "the-boring-company"}


def test_a_pinpoint_slug_is_the_subdomain():
    lines = _cdx(
        "https://zincwork.pinpointhq.com/en/postings/b61dc093-819a-4d21-a2d6-f306f7294e4d",
        "https://Carto.pinpointhq.com/",
        "https://a.b.pinpointhq.com/",          # not a single label
        "https://pinpointhq.com/pricing",       # the apex is no tenant
        "https://jobs.gem.com/zincwork",
    )
    assert ds.slugs_from_cdx(PINPOINT, lines) == {"zincwork", "carto"}
    assert PINPOINT.cdx_patterns() == ["*.pinpointhq.com"]
    assert GEM.cdx_patterns() == ["jobs.gem.com/*"]


def test_a_rippling_slug_skips_a_locale_prefix():
    lines = _cdx(
        "https://ats.rippling.com/en-US/esper/jobs/20b5eaf9-9c3c-4cdf-b4e7-00928a550492",
        "https://ats.rippling.com/nocd/jobs",
        "https://ats.rippling.com/en-GB/",       # a locale alone names no board
        "https://www.rippling.com/careers",       # not the ATS host
    )
    assert ds.slugs_from_cdx(RIPPLING, lines) == {"esper", "nocd"}
    assert RIPPLING.cdx_patterns() == ["ats.rippling.com/*"]


def test_gem_sandbox_and_test_boards_are_rejected_and_real_ones_are_not():
    # Each of these was admitted by the posting gate on a real crawl: they carry
    # fake postings (`oats-testing` had 133).
    for junk in ("oats-testing", "checkr-sandbox", "atssandboxyello-co", "testbox",
                 "belli-test1", "ncc-2024---test-1", "microsoft-demo-gem-com",
                 "emil-ibrishimovgmail-com", "gem-ben", "gem-test-board", "interviewplanner"):
        assert GEM.reject(junk), junk
    # `turbotest-ai` is a real QA company; bare `gem` is Gem's own careers page.
    for real in ("turbotest-ai", "gem", "the-boring-company", "contest-co", "latest"):
        assert not GEM.reject(real), real
    # The other boards reject nothing.
    assert not ASHBY.reject("checkr-sandbox")


def test_a_rejected_gem_slug_never_reaches_the_live_check(tmp_path, monkeypatch, capsys):
    shipped = tmp_path / "gem_companies.json"
    shipped.write_text("[]", encoding="utf-8")
    extra = tmp_path / "extra.json"
    extra.write_text(json.dumps(["oats-testing", "cip"]), encoding="utf-8")
    monkeypatch.setattr(ds.paths, "SHIPPED_CONFIG", tmp_path)
    checked = []

    async def fake_check_all(client, board, slugs, retry, concurrency):
        checked.extend(slugs)
        return {s: ("admitted", 1) for s in slugs}

    monkeypatch.setattr(ds, "check_all", fake_check_all)
    args = ds.argparse.Namespace(boards=["gem"], extra=[f"gem={extra}"], cache_dir=str(tmp_path),
                                 cdx_attempts=1, crawls=0, concurrency=1, write=True, search=0)
    assert asyncio.run(ds.run(args)) == 0
    assert checked == ["cip"]
    assert json.loads(shipped.read_text(encoding="utf-8")) == ["cip"]
    assert "rejected    1: oats-testing" in capsys.readouterr().out


def test_rippling_demo_and_test_boards_are_rejected_and_real_ones_are_not():
    for junk in ("dunder-mifflind9878176-32e6-4590-bdf3-8f912dafa0da", "swish-dental-test"):
        assert RIPPLING.reject(junk), junk
    for real in ("texas-democratic-party", "testlabs", "contest-factory"):
        assert not RIPPLING.reject(real), real


def test_a_malformed_index_line_is_skipped_not_fatal():
    lines = ["<html>504</html>", "", json.dumps(["not", "a", "dict"])] + _cdx("jobs.ashbyhq.com/ok")
    assert ds.slugs_from_cdx(ASHBY, lines) == {"ok"}


# --- The live check ---------------------------------------------------------------


def _check(board, handler, slug="acme"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ds.check(client, board, slug, FAST_RETRY)
    return asyncio.run(go())


def test_a_board_with_postings_is_admitted_on_every_response_shape():
    assert _check(GH, lambda r: httpx.Response(200, json={"jobs": [{}, {}], "meta": {}})) == ("admitted", 2)
    assert _check(ASHBY, lambda r: httpx.Response(200, json={"jobs": [{}]})) == ("admitted", 1)
    assert _check(LEVER, lambda r: httpx.Response(200, json=[{}])) == ("admitted", 1)
    assert _check(PINPOINT, lambda r: httpx.Response(200, json={"data": [{}]})) == ("admitted", 1)
    assert _check(GEM, lambda r: httpx.Response(200, json=[{}, {}, {}])) == ("admitted", 3)


def test_a_live_board_with_no_postings_is_not_admitted():
    assert _check(GH, lambda r: httpx.Response(200, json={"jobs": []}))[0] == "empty"
    assert _check(LEVER, lambda r: httpx.Response(200, json=[]))[0] == "empty"
    assert _check(PINPOINT, lambda r: httpx.Response(200, json={"data": []}))[0] == "empty"


def test_a_404_is_not_found_and_a_persistent_503_is_unverified():
    assert _check(ASHBY, lambda r: httpx.Response(404))[0] == "not_found"
    assert _check(ASHBY, lambda r: httpx.Response(503))[0] == "unverified"
    assert _check(ASHBY, lambda r: httpx.Response(200, text="<html>"))[0] == "unverified"


def test_a_transient_503_is_retried_through():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"jobs": [{}]})

    assert _check(ASHBY, handler) == ("admitted", 1)
    assert len(calls) == 2


def test_the_check_hits_the_scrapers_own_endpoint():
    seen = []
    _check(LEVER, lambda r: seen.append(str(r.url)) or httpx.Response(200, json=[]), slug="zippi")
    assert seen[0].startswith(f"{ds.lever.BASE_URL}/zippi")
    seen.clear()
    _check(GEM, lambda r: seen.append(str(r.url)) or httpx.Response(200, json=[]), slug="cip")
    assert seen == [ds.gem.board_url("cip")]


def test_workday_and_bamboohr_are_checked_the_way_their_scrapers_ask():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"jobPostings": [{}], "result": [{}]})

    assert _check(WORKDAY, handler, slug="acme|wd5|ext") == ("admitted", 1)
    assert _check(BAMBOO, handler) == ("admitted", 1)
    post, get = seen
    assert (post.method, str(post.url)) == (
        "POST", "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/ext/jobs")
    assert json.loads(post.content)["limit"] == ds.workday.PAGE_SIZE
    assert (get.method, str(get.url)) == ("GET", "https://acme.bamboohr.com/careers/list")
    assert all(r.headers["user-agent"].startswith("Mozilla") for r in seen)


def test_an_empty_or_unknown_workday_or_bamboohr_board_is_not_admitted():
    assert _check(WORKDAY, lambda r: httpx.Response(200, json={"total": 0, "jobPostings": []}),
                  slug="acme|wd5|ext")[0] == "empty"
    assert _check(WORKDAY, lambda r: httpx.Response(422), slug="acme|wd5|ext")[0] == "not_found"
    assert _check(BAMBOO, lambda r: httpx.Response(200, json={"result": []}))[0] == "empty"


def test_workday_slugs_are_compound_and_neither_board_asks_the_crawl():
    assert ds.normalise("Acme|WD5|Ext_Careers", WORKDAY.slug_re) == "acme|wd5|ext_careers"
    assert ds.normalise("acme", WORKDAY.slug_re) is None
    assert ds.normalise("acme|wd5|ext") is None  # never a slug on any other board
    assert WORKDAY.cdx_patterns() == BAMBOO.cdx_patterns() == []


# --- Search -----------------------------------------------------------------------


def _search(board, handler, count):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ds.search_slugs(client, board, count, "k", FAST_RETRY)
    return asyncio.run(go())


def test_a_search_is_kept_to_the_boards_host_and_its_urls_become_slugs():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": [
            {"url": "https://ats.rippling.com/en-CA/acme/jobs/1"}, {"url": "https://example.com/x"}]})

    assert _search(RIPPLING, handler, 2) == ({"acme"}, None)
    assert [json.loads(r.content)["include_domains"] for r in seen] == [["ats.rippling.com"]] * 2
    assert seen[0].headers["authorization"] == "Bearer k"
    assert len(set(ds.SEARCH_QUERIES)) == len(ds.SEARCH_QUERIES)


def test_a_refused_search_stops_at_once_and_keeps_what_it_found():
    answers = [httpx.Response(200, json={"results": [{"url": "https://acme.pinpointhq.com/"}]}),
               httpx.Response(432)]
    assert _search(PINPOINT, lambda r: answers.pop(0), 5) == ({"acme"}, "HTTP 432")


def test_search_is_off_by_default_and_refuses_a_missing_key_or_another_board(monkeypatch):
    async def never(*_):
        raise AssertionError("searched without being asked")

    monkeypatch.setattr(ds, "search_slugs", never)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    assert ds.main(["--boards", "rippling", "--crawls", "0"]) == 0
    with pytest.raises(SystemExit, match="TAVILY_API_KEY"):
        ds.main(["--boards", "rippling", "--crawls", "0", "--search", "1"])
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    with pytest.raises(SystemExit, match="rippling pinpoint"):
        ds.main(["--boards", "lever", "--crawls", "0", "--search", "1"])


# --- Index pages ------------------------------------------------------------------


def test_a_failed_index_page_is_reported_and_the_rest_are_kept(tmp_path):
    def handler(request):
        params = request.url.params
        if params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 2})
        if params["page"] == "0":
            return httpx.Response(200, text="\n".join(_cdx("jobs.ashbyhq.com/one")) + "\n")
        return httpx.Response(504)

    async def go():
        failed: list[str] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            lines = await ds.cdx_lines(client, "CC-X", "jobs.ashbyhq.com/*", tmp_path,
                                       FAST_RETRY, failed, pause_s=0)
        return lines, failed

    lines, failed = asyncio.run(go())
    assert ds.slugs_from_cdx(ASHBY, lines) == {"one"}
    assert len(failed) == 1 and "page 1" in failed[0]
    # Only the page that answered is cached, so a rerun asks again for page 1.
    cached = sorted(p.name for p in tmp_path.iterdir())
    assert any(n.endswith("__0.jsonl") for n in cached)
    assert not any(n.endswith("__1.jsonl") for n in cached)


def test_a_page_cut_off_with_a_200_is_retried_and_never_cached(tmp_path):
    # Measured on the live index: a 200 whose body stops inside a URL. Caching it
    # would make every later run read the short page as the whole one.
    whole = "\n".join(_cdx("jobs.ashbyhq.com/one", "jobs.ashbyhq.com/two")) + "\n"
    cut = whole[: whole.index("two") + 1]
    bodies = {"0": [cut, whole], "1": [cut, cut, cut]}

    def handler(request):
        params = request.url.params
        if params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 2})
        return httpx.Response(200, text=bodies[params["page"]].pop(0))

    async def go():
        failed: list[str] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            lines = await ds.cdx_lines(client, "CC-X", "jobs.ashbyhq.com/*", tmp_path,
                                       FAST_RETRY, failed, pause_s=0, attempts=3)
        return lines, failed

    lines, failed = asyncio.run(go())
    assert ds.slugs_from_cdx(ASHBY, lines) == {"one", "two"}
    assert failed and "page 1" in failed[0] and "cut off" in failed[0]
    assert not any(p.name.endswith("__1.jsonl") for p in tmp_path.iterdir())


def test_page_completeness():
    assert ds.page_is_complete('{"url": "a"}\n{"url": "b"}\n')
    assert not ds.page_is_complete('{"url": "a"}\n{"url": "b')
    assert not ds.page_is_complete('{"url": "a"}\n{"url": "b"}')
    assert not ds.page_is_complete("")
    assert not ds.page_is_complete("<html>502</html>\n")


# --- Merge ------------------------------------------------------------------------


def test_merge_only_adds_and_keeps_the_file_format(tmp_path):
    path = tmp_path / "lever_companies.json"
    path.write_bytes(b'[\r\n  "kpmg",\r\n  "zeta"\r\n]')
    assert ds.merge(path, {"alpha", "zeta"}) == 1
    raw = path.read_bytes()
    assert json.loads(raw) == ["alpha", "kpmg", "zeta"]
    assert raw == b'[\r\n  "alpha",\r\n  "kpmg",\r\n  "zeta"\r\n]'


def test_merge_with_nothing_new_leaves_the_file_untouched(tmp_path):
    path = tmp_path / "x.json"
    path.write_bytes(b'[\n  "a",\n  "b"\n]\n')
    assert ds.merge(path, set()) == 0
    assert ds.merge(path, {"a"}) == 0
    assert path.read_bytes() == b'[\n  "a",\n  "b"\n]\n'


def test_nothing_in_the_tool_removes_a_slug():
    # The add-only rule is structural: the merge is a union, and the only other
    # writer is the Greenhouse dead list, a separate file recomputed whole. A change
    # that removes slugs from a company list must remove this test.
    source = (paths.ROOT / "scripts" / "discover_slugs.py").read_text(encoding="utf-8")
    assert source.count("write_bytes(") == 2
    assert re.findall(r"write_list\((\w+)", source) == ["path", "dead_path"]  # def, one call
    assert "set(existing) | admitted" in source
    assert not re.search(r"\.(remove|discard)\(", source)


# --- The shipped lists ------------------------------------------------------------


def test_the_shipped_lists_are_sorted_unique_and_lowercase():
    for board in ds.BOARDS.values():
        slugs = json.loads((paths.SHIPPED_CONFIG / board.filename).read_text(encoding="utf-8"))
        assert slugs == sorted(set(slugs)), board.filename
        assert all(s == s.strip().lower() and s for s in slugs), board.filename
