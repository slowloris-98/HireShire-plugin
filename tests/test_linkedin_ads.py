from types import SimpleNamespace

from hireshire import linkedin_ads as la
from hireshire.reporting import overview
from hireshire.storage.db import Database


def test_real_hiring_ads_match():
    assert la.classify("We're hiring an AI Builder, AI Engineer, and more.")[1] == "AI Builder"
    assert la.classify("HIRING: Senior Applied AI Engineers, remote")[1] == "AI Engineers"
    assert la.classify("Now hiring a Machine Learning Engineer in Berlin")
    assert la.classify("We're looking for an AI-Native Product Engineer, fully remote")[1] == \
        "AI-Native Product Engineer"


def test_keyword_noise_from_the_library_does_not_match():
    # the real false positives LinkedIn returned for "hiring ai builder"
    assert la.classify("save the cost of hiring an attorney. The builder asks the questions") is None
    assert la.classify("We're hiring a Senior Specialist. We're building agentic AI everywhere.") is None
    assert la.classify("Try our AI website builder. Stop hiring agencies.") is None
    # both present but far apart: two unrelated sentences
    assert la.classify("hiring is hard. " + "x" * 400 + " meet our AI engineer") is None


def test_parse_page_reads_ids_and_token():
    html = ('<a href="/ad-library/detail/111">x</a><a href="/ad-library/detail/111">y</a>'
            '<a href="/ad-library/detail/222">z</a>'
            '<code id="paginationMetadata" style="display: none"><!--{"isLastPage":false,'
            '"paginationToken":"222-1796347520016"}--></code>')
    assert la.parse_page(html) == (["111", "222"], "222-1796347520016", False)
    assert la.token_ms("222-1796347520016") == 1796347520016
    assert la.parse_page("<html></html>") == ([], None, True)


def test_agency_and_job_seeker_ads_are_dropped():
    assert la.classify("Need senior AI engineers? We're hiring them on contract for your team") is None
    assert la.classify("I'm looking for my next role. Companies hiring an AI Engineer, ping me") is None


def test_role_pattern_follows_the_setup_keywords():
    role = la.role_pattern(["designer", "product manager"])
    assert la.classify("We're hiring a Product Manager in Austin", role)[1] == "Product Manager"
    assert la.classify("We're hiring an AI Engineer", role) is None
    assert la.role_pattern([]) is la.AI_ROLE


def test_links_resolve_to_a_board_and_a_scraped_job():
    html = ('<a data-tracking-will-navigate href="https://jobs.lever.co/Acme/ab-12?x=1&amp;y=2">go</a>'
            '<a data-tracking-will-navigate href="https://www.linkedin.com/help">help</a>')
    target = la.interstitial_target(html)
    assert target == "https://jobs.lever.co/Acme/ab-12?x=1&y=2"
    assert la.board_of(target) == ("lever", "acme")
    assert la.board_of("https://job-boards.greenhouse.io/acme/jobs/123") == ("greenhouse", "acme")
    assert la.board_of("https://apply.workable.com/acme/j/4B8") is None
    jobs = [SimpleNamespace(job_id="ab-1"), SimpleNamespace(job_id="ab-12")]
    assert la.job_in(jobs, target).job_id == "ab-12"  # not the prefix "ab-1"


def test_ads_are_stored_once_and_shown_per_scope(tmp_path):
    db = Database(tmp_path / "t.db")
    db.insert_ad({"ad_id": "1", "run_id": "r1", "advertiser": "Acme", "ran": "Ran Dec 1",
                  "text": "We're hiring <b>", "url": "https://x/1", "role": "AI Engineer"})
    db.insert_ad({"ad_id": "1", "run_id": "r2", "role": "changed"})  # first write wins
    db.insert_ad({"ad_id": "2", "run_id": "r1"})                      # seen, not kept
    db.insert_ad({"ad_id": "3", "run_id": "r1", "role": "AI Engineer", "job_id": "j"})  # became a job
    assert db.ad_ids() == {"1", "2", "3"}
    assert [a["ad_id"] for a in db.load_ads()] == ["1"]
    assert db.load_ads(["r1"])[0]["role"] == "AI Engineer"
    assert db.load_ads(["r2"]) == [] and db.load_ads([]) == []

    html = overview._ads_section(db.load_ads())
    assert 'id="acc:ads"' in html and 'id="ad:1"' in html
    assert "LinkedIn ads and posts" in html and "&lt;b&gt;" in html
    # Not the job grid: an ad row stacks title over sub-line (`.job.ad`).
    assert 'class="job ad"' in html
    assert "Nothing yet." in overview._ads_section([])


def test_ads_show_a_brief_summary_newest_run_first(tmp_path):
    db = Database(tmp_path / "t.db")
    for ad_id, ran in [("old", "Ran from Dec 1, 2026 to Dec 9, 2026"), ("undated", ""),
                       ("new", "Ran from Dec 12, 2026 to Dec 13, 2026"),
                       ("mid", "Ran from Dec 8, 2026 to Dec 12, 2026")]:
        db.insert_ad({"ad_id": ad_id, "run_id": "r1", "ran": ran, "role": "AI Engineer",
                      "text": "We are hiring " + "word " * 80 + "TAIL", "url": "https://x/" + ad_id})
    ads = db.load_ads()
    assert [a["ad_id"] for a in ads] == ["new", "mid", "old", "undated"]
    html = overview._ads_section(ads)
    assert "We are hiring word" in html and "…" in html and "TAIL" not in html
    assert "View ad →" in html


def test_an_ad_linking_to_a_scraped_board_becomes_that_posting(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    import httpx

    from hireshire.models.job import Job, Location

    monkeypatch.setattr(la, "DELAY_S", 0)
    pages = {
        "/ad-library/search": '<a href="/ad-library/detail/7">v</a>'
                              '<code id="paginationMetadata"><!--{"isLastPage":true}--></code>',
        "/ad-library/detail/7": '<p class="commentary__content">We are hiring an AI Engineer</p>'
                                '<a href="https://lnkd.in/abc">apply</a>',
        "/abc": '<a data-tracking-will-navigate href="https://jobs.lever.co/acme/ab-12">go</a>',
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text=pages[r.url.path])))
    now = datetime.now(timezone.utc)
    job = Job(source="lever", board_token="Acme", job_id="ab-12", title="AI Engineer",
              location=Location(name="Remote"), absolute_url="https://jobs.lever.co/acme/ab-12",
              updated_at=now, scraped_at=now)

    class Lever:
        async def fetch_all(self, token):
            assert token == "Acme"  # the slug list's spelling, so the key matches the scrape
            return [job]

    db = Database(tmp_path / "t.db")
    q: asyncio.Queue = asyncio.Queue()
    kw = dict(client=client, db=db, run_id="r1", queries=["hiring ai engineer"], lookback_h=24,
              scrapers={"lever": Lever()}, known_slugs={("lever", "acme"): "Acme"},
              keep=lambda j: True, out_queue=q, role=la.AI_ROLE)
    assert asyncio.run(la.run(**kw)) == 1
    assert q.get_nowait() == ("Acme", [job])
    assert db.load_ads() == []                      # a job, so not on the ads tab
    assert asyncio.run(la.run(**kw)) == 0           # seen: the next sweep skips it


def _sweep(tmp_path, handler, queries):
    """One `run` over a fake LinkedIn; returns (jobs found, db, requested paths)."""
    import asyncio

    import httpx

    seen = []

    def record(r):
        seen.append((r.url.path, r.url.params.get("keyword")))
        return handler(r)

    db = Database(tmp_path / "t.db")
    client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    found = asyncio.run(la.run(client=client, db=db, run_id="r1", queries=queries,
                               lookback_h=24, scrapers={}, known_slugs={},
                               keep=lambda j: True, out_queue=None, role=la.AI_ROLE))
    return found, db, seen


_AD = '<p class="commentary__content">We are hiring an AI Engineer in Berlin</p>'


def _page(ids, last=False, token="9-9999999999999"):
    links = "".join(f'<a href="/ad-library/detail/{i}">v</a>' for i in ids)
    meta = '{"isLastPage":true}' if last else '{"isLastPage":false,"paginationToken":"%s"}' % token
    return f'{links}<code id="paginationMetadata"><!--{meta}--></code>'


def test_a_block_mid_sweep_keeps_what_earlier_phrases_saved(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(la, "DELAY_S", 0)

    def handler(r):
        if r.url.path == "/ad-library/search":
            if r.url.params["keyword"] == "two":
                return httpx.Response(403)
            return httpx.Response(200, text=_page(["1"], last=True))
        return httpx.Response(200, text=_AD)

    found, db, paths = _sweep(tmp_path, handler, ["one", "two", "three"])
    assert found == 0 and db.ad_ids() == {"1"}
    assert [a["ad_id"] for a in db.load_ads()] == ["1"]
    assert ("/ad-library/search", "three") not in paths  # stopped at the block


def test_a_dropped_connection_is_a_block_not_a_crash(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(la, "DELAY_S", 0)

    def handler(r):
        raise httpx.ConnectTimeout("dropped", request=r)

    found, db, paths = _sweep(tmp_path, handler, ["one", "two"])
    assert found == 0 and db.ad_ids() == set() and len(paths) == 1


def test_paging_stops_at_ads_already_seen(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(la, "DELAY_S", 0)
    monkeypatch.setattr(la, "token_ms", lambda t: 10**15)  # never older than the cutoff

    def handler(r):
        if r.url.path == "/ad-library/search":
            return httpx.Response(200, text=_page(["1", "2"]))
        if r.url.path == "/ad-library/searchPaginationFragment":
            return httpx.Response(200, text=_page(["3"]))
        return httpx.Response(200, text=_AD)

    _, db, first = _sweep(tmp_path, handler, ["one"])
    assert sum(p == "/ad-library/searchPaginationFragment" for p, _ in first) == la.MAX_PAGES - 1
    _, _, second = _sweep(tmp_path, handler, ["one"])  # same db file: all seen now
    assert second == [("/ad-library/search", "one")]
