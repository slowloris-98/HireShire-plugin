"""Offline tests for the direct career-portal scrapers.

Everything here parses fixture strings — no network. The fixtures are trimmed
copies of what each portal actually served, so a handler regression shows up
without waiting on a live scrape.

The raw->staged normalisation tests that used to live here went with
hireshire/direct/normalize.py, which only served the browser-driven
/scrape-direct path that this plugin does not ship.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from hireshire.direct.locations import (
    filter_haystack, infer_country, normalize_location,
)
from hireshire.direct.portal_locations import (
    US_STATE_ABBREVS, US_STATE_BY_ABBREV, US_STATES,
)
from hireshire.direct.staging import make_job_id
from hireshire.scrapers.handlers import (
    amazon, apple, appliedmaterials, eightfold, google, intuit, lumen, meta, microsoft,
    qualcomm, rivian,
)

NOW = datetime(2026, 8, 7, 2, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# location normalisation
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Atlanta, Georgia", "United States"),           # Intuit: full state name
    ("Mountain View, CA, USA", "United States"),      # Google: abbrev + USA
    ("Menlo Park, CA +3 locations", "United States"),  # Meta: abbrev + suffix
    ("United States, Washington, Redmond", "United States"),  # Microsoft
    ("Bengaluru, Karnataka, India", "India"),
    ("India", "India"),
    ("Dublin, Ireland", "Ireland"),                  # any country in the table
    ("Toronto, Ontario", "Canada"),
    ("Indianapolis, Indiana", "United States"),       # whole words: not India
    ("Busan, South Korea", "South Korea"),            # whole words: "usa" is in Busan
    ("Albuquerque, New Mexico", "United States"),     # the state, not Mexico
    ("Hong Kong", None),
    ("", None),
    # A country's own aliases resolve it, not just its name and the cities we
    # happened to list. Without these, a user scoped to the UK lost every British
    # city outside the shipped four.
    ("Bristol, UK", "United Kingdom"),
    ("Leeds, England", "United Kingdom"),
    ("Glasgow, Scotland", "United Kingdom"),
    ("Rotterdam, Holland", "Netherlands"),
    ("Seoul, Korea", "South Korea"),
    # Bare "US" is a US spelling. Thousands of real postings write only this.
    ("Remote - US", "United States"),
    ("Remote (US)", "United States"),
    ("US Remote ", "United States"),          # trailing space: infer_country strips
    ("US", "United States"),
    ("Tempe, US", "United States"),
    # Ordering guards for the city table. US cities are matched BEFORE the
    # per-country loop, so a bare entry would steal the foreign city of that name.
    # These three are why "chantilly, va" is qualified and why neither "trenton"
    # nor "hanover" is in the table at all.
    ("Chantilly, France", "France"),
    ("Trenton, Ontario", "Canada"),
    ("Hanover, Germany", "Germany"),
])
def test_infer_country(raw, expected):
    assert infer_country(raw) == expected


@pytest.mark.parametrize("raw", [
    "Minsk, Belarus", "Aarhus, Denmark", "Mauritius", "Limassol, Cyprus",
    "Pegasus Bay", "Celsius", "campus", "versus", "Haus", "Busan",
])
def test_a_word_merely_containing_us_is_not_the_united_states(raw):
    """`_US_MARKER_RE` carries bare "us", so the whole-word guard is load-bearing."""
    assert infer_country(raw) != "United States"


def test_the_state_tuples_are_derived_from_one_table():
    """Two hand-kept tuples drifted once; `US_STATE_BY_ABBREV` is now the only copy."""
    assert US_STATE_ABBREVS == tuple(US_STATE_BY_ABBREV)
    assert US_STATES == tuple(US_STATE_BY_ABBREV.values())
    assert len(US_STATE_BY_ABBREV) == 52          # 50 states + DC + PR
    assert len(set(US_STATES)) == 52              # no name written twice
    for abbrev in US_STATE_ABBREVS:
        assert len(abbrev) == 2 and abbrev.isupper(), abbrev
    # "AS" would make the bare word "as" resolve to the US in `scope._ABBREVS`.
    assert "AS" not in US_STATE_BY_ABBREV
    # `US_STATES` feeds Country.regions, which scope.py resolves as user terms.
    assert "california" in US_STATES and "puerto rico" in US_STATES


def test_filter_haystack_spells_out_an_abbreviated_state():
    """The gate's own text. A filter saying "california" must match "Foster City, CA"."""
    hay = filter_haystack("Foster City, CA")
    assert "california" in hay
    assert "united states" in hay
    assert hay == hay.lower()


def test_filter_haystack_leaves_normalize_location_alone():
    """It must not change what the direct handlers store on the job."""
    assert normalize_location("Foster City, CA") == "Foster City, CA, United States"
    assert "california" not in normalize_location("Foster City, CA")


def test_filter_haystack_does_not_invent_a_state_or_country():
    assert filter_haystack("") == ""
    assert filter_haystack("Hong Kong") == "hong kong"
    # Already spelled out: appended once, never twice.
    assert filter_haystack("Atlanta, Georgia").count("georgia") == 1


def test_normalize_appends_country_so_the_existing_filter_matches():
    terms = ["united states", "remote", "india"]
    # The whole point: these three would ALL fail a naive substring match.
    for raw in ("Atlanta, Georgia", "Mountain View, CA, USA", "Menlo Park, CA"):
        assert any(t in normalize_location(raw).lower() for t in terms), raw


def test_normalize_leaves_foreign_locations_unmatched():
    terms = ["united states", "remote", "india"]
    for raw in ("Dublin, Ireland", "Hong Kong", "London, UK"):
        assert not any(t in normalize_location(raw).lower() for t in terms), raw


def test_normalize_names_every_table_country_so_a_country_filter_matches():
    assert normalize_location("London, UK") == "London, UK, United Kingdom"
    assert normalize_location("Toronto, Ontario") == "Toronto, Ontario, Canada"
    assert normalize_location("Dublin, Ireland") == "Dublin, Ireland"


def test_normalize_does_not_append_a_country_the_string_already_names():
    raw = "United States, Washington, Redmond"
    assert normalize_location(raw) == raw
    # "USA" reads as US to a human but is not a substring of "united states".
    assert normalize_location("Mountain View, CA, USA") == "Mountain View, CA, USA, United States"


def test_normalize_does_not_duplicate_an_existing_country():
    assert normalize_location("Bengaluru, India") == "Bengaluru, India"
    assert normalize_location("") == ""


# --------------------------------------------------------------------------
# handler parsing
# --------------------------------------------------------------------------

APPLE_HTML = (
    'window.__staticRouterHydrationData = JSON.parse(' + json.dumps(json.dumps({
        "loaderData": {"root": {"searchResults": [{
            "positionId": "200676458",
            "postingTitle": "Display Algorithm Engineer",
            "transformedPostingTitle": "display-algorithm-engineer",
            "jobSummary": "The Display Intelligence team ...",
            "postingDate": "Aug 06, 2026",
            # deliberately the request time — must be ignored
            "postDateInGMT": "2026-08-07T02:06:08.986570653Z",
            "reqId": "200676458-3401",
            "team": {"teamName": "Hardware"},
            "locations": [{"city": "Cupertino", "stateProvince": "California",
                           "countryName": "United States of America"}],
        }]}}
    })) + ');'
)


def test_apple_parses_hydration_blob():
    jobs = apple._extract(APPLE_HTML, NOW)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.job_id == make_job_id("apple", "200676458")
    assert job.source == "direct" and job.board_token == "apple"
    assert str(job.absolute_url).endswith("/200676458/display-algorithm-engineer")
    assert job.content_text, "Apple carries its description in the list payload"
    assert "United States" in job.location.name


def test_apple_ignores_postDateInGMT():
    """postDateInGMT is the server's 'now' — using it makes every job look new."""
    job = apple._extract(APPLE_HTML, NOW)[0]
    assert job.updated_at.date() == datetime(2026, 8, 6).date()


def test_apple_tolerates_missing_hydration():
    assert apple._extract("<html><body>nothing here</body></html>", NOW) == []


GOOGLE_HTML = """
<html><body>
<a href="jobs/results/95656825013052102-product-manager-pixel-ai-hardware?page=1">x</a>
<a href="jobs/results/113671223522534086-field-sales-manager-iii?page=1">y</a>
<a href="jobs/results/95656825013052102-product-manager-pixel-ai-hardware?page=1">dup</a>
</body></html>
"""


def test_google_regex_finds_ids_that_a_dom_parse_would_miss():
    pairs = list(dict.fromkeys(google._RESULT.findall(GOOGLE_HTML)))
    assert len(pairs) == 2, "must dedupe repeated anchors"
    assert pairs[0][0] == "95656825013052102"


def test_google_slug_becomes_a_title_the_gate_can_match():
    job = google._parse_job("123", "software-engineer-iii-performance", NOW)
    assert "software engineer" in job.title.lower()
    assert job.detail_path == "software-engineer-iii-performance"
    assert job.content_text is None, "Google defers its description to the funnel"


def test_google_list_location_survives_the_scraper_location_filter():
    """Regression: the list exposes no per-job location. Emitting "N/A" made
    scraper.py's filter drop the entire board before the funnel could hydrate it."""
    from scraper import _matches_location

    job = google._parse_job("123", "software-engineer", NOW)
    assert _matches_location(job, ["united states", "remote", "india"])


INTUIT_FRAGMENT = """
<ul id="search-results-list">
  <li><a class="sr-item" data-job-id="23185"
         href="/job/san-diego/manager-2-software-engineer/27595/98862572160"
         data-title="Manager 2, Software Engineer">
      <span class="job-location">San Diego, California</span></a></li>
</ul>
"""


def test_intuit_parses_the_html_fragment():
    from bs4 import BeautifulSoup
    anchor = BeautifulSoup(INTUIT_FRAGMENT, "lxml").select_one("a.sr-item[data-job-id]")
    job = intuit._parse_job(anchor, NOW)
    assert job.job_id == make_job_id("intuit", "23185")
    assert job.title == "Manager 2, Software Engineer"
    assert str(job.absolute_url).startswith("https://jobs.intuit.com/job/")
    assert "United States" in job.location.name


class _Response:
    def __init__(self, text: str = "", payload=None):
        self.text = text if payload is None else json.dumps(payload)
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload


class _Ctx:
    """Stands in for DirectScraper: canned responses, every request recorded."""

    def __init__(self, *responses, max_pages=5, cutoff=None, scope=None):
        self._responses = list(responses)
        self.max_pages, self.cutoff, self.scope = max_pages, cutoff, scope
        self.calls: list[tuple[str, str, dict | None]] = []

    async def get(self, url, headers=None):
        self.calls.append(("GET", url, None))
        return self._responses.pop(0) if self._responses else _Response(payload={})

    async def post(self, url, data, headers=None):
        self.calls.append(("POST", url, {**data, **(headers or {})}))
        return self._responses.pop(0)


AMAZON_ENTRY = {
    "id_icims": "10558337",
    "title": "SCE - Deal Lead, Startups ",
    "posted_date": "August  6, 2026",
    "updated_time": "13 minutes",   # relative, moves on every edit — must be ignored
    "normalized_location": "San Francisco, California, USA",
    "location": "US, CA, San Francisco",
    "job_path": "/en/jobs/10558337/sce-deal-lead-startups",
    "job_category": "Sales, Advertising, & Account Management",
    "description": "Amazon Web Services (AWS) is seeking a Deal Lead.<br/>",
    "basic_qualifications": "- 7+ years of experience working with customers",
    "preferred_qualifications": "- MBA",
}


def test_amazon_parses_the_search_json():
    job = amazon._extract({"jobs": [AMAZON_ENTRY]}, NOW)[0]
    assert job.job_id == make_job_id("amazon", "10558337")
    assert job.title == "SCE - Deal Lead, Startups"
    assert str(job.absolute_url) == (
        "https://www.amazon.jobs/en/jobs/10558337/sce-deal-lead-startups")
    assert "United States" in job.location.name
    assert job.updated_at.date() == datetime(2026, 8, 6).date()


def test_amazon_carries_the_qualifications_the_yoe_gate_reads():
    job = amazon._extract({"jobs": [AMAZON_ENTRY]}, NOW)[0]
    assert "7+ years" in job.content_text and "Deal Lead" in job.content_text
    assert "<br" not in job.content_text


def test_amazon_stops_paging_once_a_whole_page_is_past_the_cutoff():
    old = {"jobs": [AMAZON_ENTRY]}
    ctx = _Ctx(_Response(payload=old), _Response(payload=old),
               cutoff=NOW + timedelta(days=30))
    jobs = asyncio.run(amazon.fetch_list(ctx, "amazon"))
    assert len(jobs) == 1 and len(ctx.calls) == 1


MICROSOFT_ENTRY = {
    "id": 1970393557002687,
    "displayJobId": "200057083",
    "name": "Senior Media Systems & Engineer Lead",
    "locations": ["United States, Washington, Redmond"],
    "standardizedLocations": ["US"],   # the short form names no country
    "postedTs": 1786068000,
    "department": "Technical Support Engineering",
}


def test_microsoft_reads_the_long_location_and_posting_time():
    job = microsoft._parse_job(MICROSOFT_ENTRY, NOW)
    assert job.job_id == make_job_id("microsoft", "1970393557002687")
    assert "United States" in job.location.name
    assert job.updated_at == datetime.fromtimestamp(1786068000, tz=timezone.utc)
    assert job.requisition_id == "200057083"
    assert job.content_text is None, "Microsoft defers its description to the funnel"
    assert str(job.absolute_url).endswith("/careers/job/1970393557002687")


def test_microsoft_walks_each_country_and_dedupes():
    from hireshire.direct.scope import resolve_scope
    page = _Response(payload={"data": {"positions": [MICROSOFT_ENTRY]}})
    empty = _Response(payload={"data": {"positions": []}})
    ctx = _Ctx(page, empty, page, empty, scope=resolve_scope(["united states", "india"]))
    jobs = asyncio.run(microsoft.fetch_list(ctx, "microsoft"))
    assert len(jobs) == 1
    assert [u for _, u, _ in ctx.calls if "start=0" in u] == [
        microsoft.list_url("United States", 1), microsoft.list_url("India", 1)]


def test_microsoft_detail_fills_the_description():
    job = microsoft._parse_job(MICROSOFT_ENTRY, NOW)
    html = "<b>Overview</b><div><p>" + "Lead media engineering. " * 20 + "</p></div>"
    ctx = _Ctx(_Response(payload={"data": {"jobDescription": html}}))
    out = asyncio.run(microsoft.fetch_detail(ctx, job))
    assert not out.detail_fetch_failed and out.content_text.startswith("Overview")
    assert "position_id=1970393557002687" in ctx.calls[0][1]


# Trimmed from careers.lumen.com/api/pcsx/search. The short form turns
# "Remote, United States" into Oregon; only the long form may be read.
LUMEN_REMOTE = {
    "id": 1133916257216,
    "displayJobId": "343990",
    "name": "SR SOFTWARE ENGINEER",
    "locations": ["Remote, United States"],
    "standardizedLocations": ["Remote, OR, US"],
    "postedTs": 1793903625,
    "department": None,
}
LUMEN_INDIA = {
    "id": 1133916327843,
    "displayJobId": "344087",
    "name": "SR SOFTWARE DEV CONSULTANT I-INDIA",
    "locations": ["BANGALORE, IND", "NOIDA, IND"],
    "standardizedLocations": ["Bengaluru, KA, IN", "Noida, UP, IN"],
    "postedTs": 1793867814,
}
QUALCOMM_ENTRY = {
    "id": 446716096811,
    "displayJobId": "3083718",
    "name": "SAIL Platform - Lead",
    "locations": ["San Diego, California, United States of America"],
    "standardizedLocations": ["San Diego, CA, US"],
    "postedTs": 1793836800,
    "department": "Software Engineering",
}


def test_lumen_reads_the_long_location_not_the_oregon_misreading():
    job = eightfold.parse_job(lumen.TENANT, LUMEN_REMOTE, NOW)
    assert job.board_token == "lumen"
    assert job.job_id == make_job_id("lumen", "1133916257216")
    assert "United States" in job.location.name
    assert "OR" not in job.location.name.split(", ")
    assert str(job.absolute_url) == "https://careers.lumen.com/careers/job/1133916257216"

    india = eightfold.parse_job(lumen.TENANT, LUMEN_INDIA, NOW)
    assert infer_country(india.location.name) == "India"


def test_qualcomm_job_names_its_country_and_defers_the_description():
    job = eightfold.parse_job(qualcomm.TENANT, QUALCOMM_ENTRY, NOW)
    assert job.job_id == make_job_id("qualcomm", "446716096811")
    assert infer_country(job.location.name) == "United States"
    assert job.departments[0].name == "Software Engineering"
    assert job.content_text is None
    assert str(job.absolute_url).startswith("https://careers.qualcomm.com/careers/job/")


def test_eightfold_integer_requisition_number_does_not_drop_the_job():
    # Deutsche Telekom, Ascendion and Al-Ghurair send some of these as integers.
    integer = {**QUALCOMM_ENTRY, "displayJobId": 563465375016252}
    assert eightfold.parse_job(qualcomm.TENANT, integer, NOW).requisition_id == "563465375016252"

    missing = {**QUALCOMM_ENTRY, "displayJobId": None}
    assert eightfold.parse_job(qualcomm.TENANT, missing, NOW).requisition_id is None


# Trimmed from careers.appliedmaterials.com/api/pcsx/search: the long form is terse,
# with no space after the comma and no country.
AMAT_ENTRY = {
    "id": 790318649414,
    "displayJobId": "R2531234",
    "name": "Process Engineer",
    "locations": ["Santa Clara,CA"],
    "standardizedLocations": ["Santa Clara, CA, US"],
    "postedTs": 1794100000,
}


@pytest.mark.parametrize("handler,entry", [
    (lumen, LUMEN_INDIA), (qualcomm, QUALCOMM_ENTRY), (appliedmaterials, AMAT_ENTRY)])
def test_eightfold_tenants_walk_each_country_on_their_own_host(handler, entry):
    from hireshire.direct.scope import resolve_scope
    page = _Response(payload={"data": {"positions": [entry]}})
    empty = _Response(payload={"data": {"positions": []}})
    ctx = _Ctx(page, empty, page, empty, scope=resolve_scope(["united states", "india"]))
    jobs = asyncio.run(handler.fetch_list(ctx, handler.TOKEN))
    assert len(jobs) == 1 and jobs[0].board_token == handler.TOKEN
    assert [u for _, u, _ in ctx.calls if "start=0" in u] == [
        handler.list_url("United States", 1), handler.list_url("India", 1)]
    assert infer_country(jobs[0].location.name) is not None


def test_eightfold_detail_asks_the_tenants_own_domain():
    job = eightfold.parse_job(qualcomm.TENANT, QUALCOMM_ENTRY, NOW)
    html = "<p>" + "Design GPU physical blocks. " * 20 + "</p>"
    ctx = _Ctx(_Response(payload={"data": {"jobDescription": html}}))
    out = asyncio.run(qualcomm.fetch_detail(ctx, job))
    assert not out.detail_fetch_failed and "GPU" in out.content_text
    url = ctx.calls[0][1]
    assert url.startswith("https://careers.qualcomm.com/api/pcsx/position_details?")
    assert "domain=qualcomm.com" in url and "position_id=446716096811" in url


# Trimmed from bostonscientific.eightfold.ai/api/pcsx/search: a data-file tenant,
# on Eightfold's own host rather than a vanity one.
BSCI_ENTRY = {
    "id": 563602813965056,
    "displayJobId": "637964",
    "name": "Regional Clinical Specialist",
    "locations": ["Boston US-MA, United States | US-MA-Burlington", "Peabody, MA, USA"],
    "postedTs": 1794100000,
}
BSCI_ROW = {"token": "BostonScientific", "label": "Boston Scientific",
            "base": "https://bostonscientific.eightfold.ai/", "domain": "bostonscientific.com"}


def _tenant_file(tmp_path, rows):
    path = tmp_path / "eightfold_tenants.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_a_data_file_tenant_walks_on_its_own_host_with_its_own_domain(tmp_path):
    handlers = eightfold.handlers_from_file(_tenant_file(tmp_path, [BSCI_ROW]))
    assert list(handlers) == ["bostonscientific"]          # token lowercased
    handler = handlers["bostonscientific"]
    ctx = _Ctx(_Response(payload={"data": {"positions": [BSCI_ENTRY]}}),
               _Response(payload={"data": {"positions": []}}))
    jobs = asyncio.run(handler.fetch_list(ctx, handler.TOKEN))
    assert len(jobs) == 1 and jobs[0].board_token == "bostonscientific"
    assert jobs[0].job_id == make_job_id("bostonscientific", "563602813965056")
    assert str(jobs[0].absolute_url) == (
        "https://bostonscientific.eightfold.ai/careers/job/563602813965056")
    first = ctx.calls[0][1]
    assert first.startswith("https://bostonscientific.eightfold.ai/api/pcsx/search?")
    assert "domain=bostonscientific.com" in first
    assert handler.SCOPE_COLUMN == eightfold.SCOPE_COLUMN
    assert infer_country(jobs[0].location.name) == "United States"


def test_a_data_file_tenant_hydrates_through_the_shared_detail_call(tmp_path):
    handler = eightfold.handlers_from_file(_tenant_file(tmp_path, [BSCI_ROW]))["bostonscientific"]
    job = eightfold.parse_job(handler.tenant, BSCI_ENTRY, NOW)
    html = "<p>" + "Support cardiac rhythm procedures. " * 20 + "</p>"
    out = asyncio.run(handler.fetch_detail(_Ctx(_Response(payload={"data": {"jobDescription": html}})), job))
    assert not out.detail_fetch_failed and "cardiac" in out.content_text


@pytest.mark.parametrize("content", [None, "not json", '{"a": 1}'])
def test_a_missing_or_unreadable_tenant_file_adds_nothing(tmp_path, content):
    path = tmp_path / "eightfold_tenants.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert eightfold.handlers_from_file(path) == {}


def test_a_malformed_tenant_row_is_skipped_and_the_rest_load(tmp_path):
    rows = [{"token": "broken", "base": "https://x.eightfold.ai"}, "nonsense", BSCI_ROW,
            {**BSCI_ROW, "label": "duplicate"}]
    handlers = eightfold.handlers_from_file(_tenant_file(tmp_path, rows))
    assert list(handlers) == ["bostonscientific"]
    assert handlers["bostonscientific"].tenant.label == "Boston Scientific"
    assert handlers["bostonscientific"].tenant.base == "https://bostonscientific.eightfold.ai"


def test_a_tenant_module_wins_over_a_data_file_row_with_its_token():
    """The four tenants with modules carry notes about themselves; a data-file row
    naming one of them must not replace it in the scraper's handler table."""
    from hireshire.scrapers import direct
    for module in (microsoft, lumen, qualcomm, appliedmaterials):
        assert direct._HANDLERS[module.TOKEN] is module


def test_the_data_file_tenants_ride_the_direct_board(tmp_path):
    from hireshire import config
    (tmp_path / "direct_companies.json").write_text('["lumen"]', encoding="utf-8")
    _tenant_file(tmp_path, [BSCI_ROW, {**BSCI_ROW, "token": "lumen"}])
    tokens = [c.direct_token for c in config._load_companies_from_jsons(
        None, None, None, None, None, tmp_path / "direct_companies.json")]
    assert tokens == ["lumen", "bostonscientific"]
    # Off with the direct board: the tenant file is never read.
    assert config._load_companies_from_jsons(None, None, None, None, None, None) == []


def test_the_shipped_tenant_file_is_well_formed_and_clashes_with_no_module():
    from hireshire import paths
    from hireshire.direct import tenants
    from hireshire.scrapers import direct
    raw = json.loads((paths.SHIPPED_CONFIG / tenants.FILENAME).read_text(encoding="utf-8"))
    assert len(tenants.entries()) == len(raw), "every shipped row must load"
    toks = [r["token"] for r in raw]
    assert toks == sorted(set(toks)) and all(t == t.lower() for t in toks)
    modules = {microsoft.TOKEN, lumen.TOKEN, qualcomm.TOKEN, appliedmaterials.TOKEN}
    assert not modules & set(toks)
    assert all(direct._HANDLERS[t].tenant.domain for t in toks)


# Trimmed from careers.rivian.com/api/jobs.
RIVIAN_ENTRY = {
    "slug": "35853",
    "req_id": "35853",
    "title": "Field Service Technician - Seattle, WA",
    "description": "About Rivian ... Responsibilities ... Qualifications ...",
    "city": "Seattle", "state": "Washington", "country": "United States",
    "full_location": "Seattle, Washington",
    "categories": [{"name": " Service"}],
    "posted_date": "2026-08-06T20:05:00+0000",
    "meta_data": {"canonical_url": "https://careers.rivian.com/jobs/35853?lang=en-us"},
    "multipleLocations": False,
}
RIVIAN_MULTI = {
    **RIVIAN_ENTRY, "slug": "40001", "req_id": "40001",
    "city": "Atlanta", "state": "Georgia",
    "full_location": "Atlanta, Georgia; Irvine, California",
    "multipleLocations": True,
    "additional_locations": [
        {"city": "Irvine", "state": "California", "country": "United States"},
    ],
}


def test_rivian_builds_the_location_from_its_structured_fields():
    job = rivian._parse_job(RIVIAN_ENTRY, NOW)
    assert job.job_id == make_job_id("rivian", "35853")
    # `full_location` alone names no country; the structured fields do.
    assert job.location.name == "Seattle, Washington, United States"
    assert job.content_text.startswith("About Rivian"), "the list carries the description"
    assert job.updated_at == datetime(2026, 8, 6, 20, 5, tzinfo=timezone.utc)
    assert job.departments[0].name == "Service"
    assert str(job.absolute_url) == "https://careers.rivian.com/jobs/35853?lang=en-us"

    multi = rivian._parse_job(RIVIAN_MULTI, NOW)
    # Georgia the state, because the country is spelled out beside it.
    assert multi.location.name == (
        "Atlanta, Georgia, United States | Irvine, California, United States")
    assert infer_country(multi.location.name) == "United States"


def test_rivian_walks_unscoped_and_stops_at_a_short_page():
    full = _Response(payload={"jobs": [
        {"data": {**RIVIAN_ENTRY, "req_id": str(i), "slug": str(i)}}
        for i in range(rivian.PAGE_SIZE)]})
    short = _Response(payload={"jobs": [{"data": RIVIAN_MULTI}]})
    ctx = _Ctx(full, short, scope=None)
    jobs = asyncio.run(rivian.fetch_list(ctx, "rivian"))
    assert len(jobs) == rivian.PAGE_SIZE + 1
    assert [u for _, u, _ in ctx.calls] == [rivian.list_url(1), rivian.list_url(2)]
    assert "country" not in ctx.calls[0][1] and "location" not in ctx.calls[0][1]


def test_rivian_stops_on_a_whole_page_past_the_cutoff():
    old = _Response(payload={"jobs": [
        {"data": {**RIVIAN_ENTRY, "req_id": str(i), "posted_date": "2025-01-02T08:32:00+0000"}}
        for i in range(rivian.PAGE_SIZE)]})
    ctx = _Ctx(old, old, cutoff=NOW - timedelta(hours=24))
    asyncio.run(rivian.fetch_list(ctx, "rivian"))
    assert len(ctx.calls) == 1


META_PAGE = '<script>...["LSD",[],{"token":"AdS4sleY88c6e6f"},323]...</script>'
META_PAYLOAD = {"data": {"job_search_with_featured_jobs_v2": {
    "all_jobs": [
        {"id": "1747806499828365",
         "title": "Research Scientist,\nMachine Learning for Monetization (PhD)",
         "locations": ["Sunnyvale, CA", "Bengaluru, India"],
         "teams": ["AI Research"], "sub_teams": ["Artificial Intelligence"]},
    ],
    "featured_jobs": [
        {"id": "1747806499828365", "title": "dup", "locations": ["Menlo Park, CA"]},
        {"id": "1690022942358388", "title": "Critical Facility Engineer",
         "locations": ["Henrico, VA"], "teams": []},
    ],
}}}


def test_meta_reads_the_lsd_token_and_posts_it_twice():
    ctx = _Ctx(_Response(META_PAGE), _Response(payload=META_PAYLOAD))
    jobs = asyncio.run(meta.fetch_list(ctx, "meta"))
    method, url, sent = ctx.calls[1]
    assert (method, url) == ("POST", meta.GRAPHQL)
    assert sent["lsd"] == sent["X-FB-LSD"] == "AdS4sleY88c6e6f"
    assert sent["doc_id"] == meta.DOC_ID
    assert json.loads(sent["variables"])["search_input"]["offices"] == [], (
        "a wrong office name empties the board silently; never scope server-side")
    assert len(jobs) == 2, "featured jobs are merged in, once each"


def test_meta_title_newline_is_collapsed_and_locations_resolve():
    job = meta.extract(META_PAYLOAD, NOW)[0]
    assert job.title == "Research Scientist, Machine Learning for Monetization (PhD)"
    assert job.job_id == make_job_id("meta", "1747806499828365")
    assert str(job.absolute_url) == "https://www.metacareers.com/jobs/1747806499828365/"
    assert "India" in job.location.name


def test_meta_never_returns_an_empty_board_for_a_broken_search():
    """A stale doc_id or a missing token must read as an error, not as
    "Meta has no jobs today"."""
    with pytest.raises(meta.MetaSearchError):
        asyncio.run(meta.fetch_list(_Ctx(_Response("<html></html>")), "meta"))
    with pytest.raises(meta.MetaSearchError):
        meta.extract({"errors": [{"message": "PersistedQueryNotFound"}]}, NOW)


def test_meta_detail_reads_the_json_ld_posting():
    job = meta.extract(META_PAYLOAD, NOW)[0]
    posting = {
        "@context": "http://schema.org/", "@type": "JobPosting",
        "description": "From making valuable connections " * 10,
        "responsibilities": "Develop highly scalable classifiers.",
        "qualifications": "3+ years of experience in machine learning.",
        "datePosted": "2026-08-06T11:09:21-07:00",
    }
    html = '<script type="application/ld+json">' + json.dumps(posting) + "</script>"
    out = asyncio.run(meta.fetch_detail(_Ctx(_Response(html)), job))
    assert not out.detail_fetch_failed
    assert "3+ years" in out.content_text and "Qualifications" in out.content_text
    assert out.updated_at == datetime(2026, 8, 6, 18, 9, 21, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# cross-cutting guarantees
# --------------------------------------------------------------------------

def test_job_ids_are_namespaced_against_cross_platform_collision():
    """seen_jobs is keyed on job_id alone, so a bare portal id would collide."""
    assert make_job_id("intuit", "23185") == "direct:intuit:23185"
    assert make_job_id("apple", "23185") != make_job_id("intuit", "23185")


def test_direct_scraper_never_raises_slug_not_found():
    """A single-tenant portal has no wrong slug, so SlugNotFoundError would file a
    layout change or an outage as "no board for this slug" — a status that sends the
    reader hunting for a typo in a token that cannot be wrong."""
    import inspect
    from hireshire.scrapers import direct
    src = inspect.getsource(direct)
    assert "raise SlugNotFoundError" not in src
