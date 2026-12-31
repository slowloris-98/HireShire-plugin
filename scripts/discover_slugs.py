"""Add new Greenhouse, Lever, Ashby, Gem, Pinpoint and Rippling slugs to the shipped lists, from Common Crawl.

A maintenance tool, never run by the engine. The `config/*_companies.json` lists
only grow when someone runs this before a release; users receive the result with
the plugin update, since those lists live in ROOT.

It does not guess slugs. Common Crawl's URL index (index.commoncrawl.org) holds
every URL its crawler fetched, sorted host-first, so a prefix query such as
`jobs.ashbyhq.com/*` returns every Ashby board page someone on the web linked to.
The first path segment is the slug. Coverage is therefore whatever the crawler
reached: good for Ashby and Greenhouse, nearly nothing for Lever, whose host the
crawler barely visits. `--extra` checks slugs from any other list (the aggregator's,
say) through the same gate, and is Lever's main source. Gem (jobs.gem.com) publishes
no sitemap, so the crawl is its only source too; three crawls gave ~1,070 candidates.
Pinpoint is the one board whose slug is the *subdomain* (`zincwork.pinpointhq.com`),
so it is queried as `*.pinpointhq.com` and the slug is read off the host.
Workday and BambooHR are never queried in the crawl: they take `--extra` lists only.
`--search N` adds N Tavily searches a board for Rippling and Pinpoint, which the crawl
covers poorly. It needs TAVILY_API_KEY and spends one credit a search.

Two rules, both forced by there being no skip list (see `scraper.py`): every
shipped slug is requested on every sweep by every user, and a 404 is a deferral,
never a verdict.

- **Add only.** Nothing here removes a slug. Removal would be the 404-as-verdict
  the skip list was taken out for.
- **A slug is admitted only when its board answers with at least one posting**,
  on the same endpoint the scraper uses. A junk token (`robots.txt`, a GUID, a
  one-letter path) would otherwise become a permanent request per sweep. A board
  that fails for any other reason is reported as unverified and tried again on
  the next run.

A board can also name slugs it never admits, checked before the live request. Gem
needs this: its customers' sandbox and test boards (`oats-testing`, `checkr-sandbox`,
`microsoft-demo-gem-com`) are public, carry fake postings -- 133 on one -- and so pass
the posting gate. Rejecting a candidate is not removing a slug: it applies only to
slugs not yet shipped.

The index server is unreliable in two ways. It often answers 502/504, and it can
cut a page off mid-response while still answering 200. So pages are small (one
index block), each is retried patiently, and a page is cached only once it ends
on a whole record: a rerun asks only for the pages that failed. A crawl never
changes, so the cache never goes stale.

    python scripts/discover_slugs.py                      # dry run: report only
    python scripts/discover_slugs.py --write              # merge into config/
    python scripts/discover_slugs.py --boards ashby --crawls 1
    python scripts/discover_slugs.py --boards rippling pinpoint --crawls 0 --search 200
    python scripts/discover_slugs.py --refresh-dead --write  # recompute greenhouse_dead_slugs.json
    python scripts/discover_slugs.py --extra lever=../job-board-aggregator/data/lever_companies.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hireshire import paths  # noqa: E402
from hireshire.config import GREENHOUSE_DEAD_FILENAME  # noqa: E402
from hireshire.http_client import build_client, make_retry_decorator  # noqa: E402
from hireshire.rate_limit import RateLimiter  # noqa: E402
from hireshire.scrapers import (  # noqa: E402
    ashby, bamboohr, gem, greenhouse, lever, pinpoint, rippling, workday,
)
from hireshire.scrapers.exceptions import SlugNotFoundError  # noqa: E402

INDEX = "https://index.commoncrawl.org"
DEFAULT_CACHE = Path(__file__).resolve().parent.parent / "analysis" / "cache" / "commoncrawl"

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# Workday's compound slug: company|wd5|site.
WORKDAY_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]*\|wd\d+\|[a-z0-9][a-z0-9._-]*")

# Path segments on the board hosts that are site furniture, not boards.
_RESERVED = frozenset({
    "api", "assets", "embed", "favicon.ico", "robots.txt", "static", "v0", "v1",
})

# Statuses worth another attempt. The index server's 504 is the common one.
_RETRY_STATUSES = {429, 500, 502, 503, 504}


@dataclass(frozen=True)
class Board:
    name: str
    filename: str
    # Hosts the scraper can read. The EU hosts are left out on purpose: each
    # scraper's BASE_URL is the US API, so an EU board would never answer it.
    # Empty means the crawl is never asked and `--extra` is the only source.
    hosts: tuple[str, ...]
    check_url: Callable[[str], str]
    # A candidate this answers True for is never checked or admitted.
    reject: Callable[[str], bool] = lambda slug: False
    # True when the slug is the subdomain of `hosts[i]` rather than the first path
    # segment on it (Pinpoint).
    slug_in_host: bool = False
    slug_re: re.Pattern[str] = SLUG_RE
    headers: dict | None = None
    # The JSON body when the board's list is a POST (Workday).
    body: dict | None = None

    def cdx_patterns(self) -> list[str]:
        return [f"*.{h}" if self.slug_in_host else f"{h}/*" for h in self.hosts]


# Gem's customers' sandbox, test and demo boards, read off a real crawl:
# - `sandbox` and `demo` anywhere -- they write `atssandboxyello-co`;
# - `test` only where a word starts (`testbox`, `belli-test1`, `ncc-2024---test-1`),
#   because `turbotest-ai` is a real QA company hiring real engineers;
# - a vanity path spelled from a personal address (`emil-ibrishimovgmail-com`);
# - `gem-*`, which are Gem's own staff boards (`gem-ben` posts "Test"). Bare `gem`
#   is Gem's real careers board and is kept.
# `interviewplanner` is named outright: its postings are "Robin's Test Job".
_GEM_JUNK = re.compile(r"sandbox|demo|gmail-com|^gem-|(?:^|[-\d])test")
_GEM_NAMED_JUNK = frozenset({"interviewplanner"})


def _gem_reject(slug: str) -> bool:
    return slug in _GEM_NAMED_JUNK or bool(_GEM_JUNK.search(slug))


# Rippling's test boards, and the "Dunder Mifflin" ones its own demos leave public.
_RIPPLING_JUNK = re.compile(r"dunder-mifflin|(?:^|[-_])(?:test|demo|sandbox)(?:$|[-_\d])")

BOARDS: dict[str, Board] = {
    "greenhouse": Board(
        "greenhouse", "greenhouse_companies.json",
        ("boards.greenhouse.io", "job-boards.greenhouse.io"),
        lambda s: f"{greenhouse.BASE_URL}/{s}/jobs",
    ),
    "lever": Board(
        "lever", "lever_companies.json",
        ("jobs.lever.co",),
        lambda s: f"{lever.BASE_URL}/{s}?mode=json&limit=1",
    ),
    "ashby": Board(
        "ashby", "ashby_companies.json",
        ("jobs.ashbyhq.com",),
        lambda s: f"{ashby.BASE_URL}/{s}",
    ),
    "gem": Board(
        "gem", "gem_companies.json",
        ("jobs.gem.com",),
        gem.board_url,
        reject=_gem_reject,
    ),
    # `www` and `careers` are Pinpoint's own sites; both 404 on the live check.
    "pinpoint": Board(
        "pinpoint", "pinpoint_companies.json",
        ("pinpointhq.com",),
        pinpoint.board_url,
        slug_in_host=True,
    ),
    "rippling": Board(
        "rippling", "rippling_companies.json",
        ("ats.rippling.com",),
        rippling.board_url,
        reject=lambda s: bool(_RIPPLING_JUNK.search(s)),
    ),
    "workday": Board(
        "workday", "workday_companies.json",
        (),
        lambda s: f"{workday._WorkdayUrls(s).cxs}/jobs",
        slug_re=WORKDAY_SLUG_RE,
        headers=workday._HEADERS,
        body={"appliedFacets": {}, "limit": workday.PAGE_SIZE, "offset": 0, "searchText": ""},
    ),
    "bamboohr": Board(
        "bamboohr", "bamboohr_companies.json",
        (),
        lambda s: bamboohr.LIST_URL.format(slug=s),
        headers=bamboohr._HEADERS,
    ),
}

# Rippling prefixes some board URLs with a locale: ats.rippling.com/en-US/<slug>/jobs.
_LOCALE = re.compile(r"[a-z]{2}-[a-z]{2}", re.I)


def normalise(raw: str, slug_re: re.Pattern[str] = SLUG_RE) -> str | None:
    """A slug as the shipped lists spell it, or None when it cannot be one."""
    slug = unquote(raw).strip().lower()
    if slug in _RESERVED or slug.startswith("sitemap"):
        return None
    return slug if slug_re.fullmatch(slug) else None


def slug_from_url(board: Board, url: str) -> str | None:
    parts = urlsplit(url if "://" in url else f"https://{url}")
    host = (parts.hostname or "").lower()
    if board.slug_in_host:
        for suffix in board.hosts:
            label = host.removesuffix(f".{suffix}")
            if label != host and "." not in label:
                return normalise(label)
        return None
    if host not in board.hosts:
        return None
    segments = [s for s in parts.path.split("/") if s]
    if host == "ats.rippling.com" and segments and _LOCALE.fullmatch(segments[0]):
        segments = segments[1:]
    if not segments:
        return None
    if segments[0].lower() == "embed":
        # Greenhouse's embeds name the board in `for=`. `token=` is NOT a board:
        # on `embed/job_app` it is the job id.
        value = parse_qs(parts.query).get("for", [""])[0]
        return normalise(value) if value else None
    return normalise(segments[0])


def slugs_from_cdx(board: Board, lines: list[str]) -> set[str]:
    found: set[str] = set()
    for line in lines:
        try:
            url = json.loads(line).get("url")
        except (json.JSONDecodeError, AttributeError):
            continue
        if url and (slug := slug_from_url(board, url)):
            found.add(slug)
    return found


# --- Common Crawl ---------------------------------------------------------------


def _retrying(attempts: int):
    return make_retry_decorator(attempts)


async def _get(client: httpx.AsyncClient, url: str, params: dict, retry,
               headers: dict | None = None, body: dict | None = None) -> httpx.Response:
    """A GET, or a POST of `body` when there is one."""
    @retry
    async def once() -> httpx.Response:
        response = await client.request("GET" if body is None else "POST", url,
                                        params=params, headers=headers, json=body)
        if response.status_code in _RETRY_STATUSES:
            response.raise_for_status()
        return response

    return await once()


async def newest_crawls(client: httpx.AsyncClient, count: int, retry) -> list[str]:
    response = await _get(client, f"{INDEX}/collinfo.json", {}, retry)
    response.raise_for_status()
    return [c["id"] for c in response.json()[:count]]


def _cache_name(crawl: str, pattern: str, page_size: int, suffix: str) -> str:
    return f"{crawl}__{re.sub(r'[^a-z0-9.]+', '_', pattern.lower())}__ps{page_size}__{suffix}"


def page_is_complete(text: str) -> bool:
    """The index server can stop mid-page and still answer 200: measured, a page
    of 8,105 lines came back as 2,232, cut off inside a URL. Nothing in the status
    says so, and caching that page would silently shrink every later run. A whole
    page ends on a newline, and its last line is a whole record."""
    if not text.endswith("\n"):
        return False
    last = text.rstrip("\n").rsplit("\n", 1)[-1]
    try:
        return isinstance(json.loads(last), dict)
    except json.JSONDecodeError:
        return False


async def cdx_lines(
    client: httpx.AsyncClient, crawl: str, pattern: str, cache: Path, retry,
    failed: list[str], pause_s: float = 1.0, page_size: int = 1, attempts: int = 3,
) -> list[str]:
    """Every index line for one pattern in one crawl. A page that still fails
    after its retries is named in `failed` and skipped, never fatal.

    `page_size` is in index blocks of ~3,000 lines. The server's default of 5
    makes a page slow enough to be cut off; one block answers in a few seconds."""
    endpoint = f"{INDEX}/{crawl}-index"
    count_file = cache / _cache_name(crawl, pattern, page_size, "pages.json")
    if count_file.exists():
        pages = json.loads(count_file.read_text(encoding="utf-8"))["pages"]
    else:
        try:
            response = await _get(
                client, endpoint,
                {"url": pattern, "showNumPages": "true", "pageSize": str(page_size)}, retry,
            )
        except httpx.HTTPError as exc:
            failed.append(f"{crawl} {pattern} (page count: {exc})")
            return []
        await asyncio.sleep(pause_s)
        if response.status_code == 404:  # no captures for this pattern at all
            pages = 0
        elif response.status_code != 200:
            failed.append(f"{crawl} {pattern} (page count: HTTP {response.status_code})")
            return []
        else:
            pages = response.json()["pages"]
        count_file.write_text(json.dumps({"pages": pages}), encoding="utf-8")

    lines: list[str] = []
    for page in range(pages):
        page_file = cache / _cache_name(crawl, pattern, page_size, f"{page}.jsonl")
        if page_file.exists():
            lines += page_file.read_text(encoding="utf-8").splitlines()
            continue
        params = {"url": pattern, "output": "json", "fl": "url",
                  "pageSize": str(page_size), "page": str(page)}
        text, problem = None, ""
        for _ in range(attempts):
            try:
                response = await _get(client, endpoint, params, retry)
            except httpx.HTTPError as exc:
                problem = str(exc).splitlines()[0]
                break
            finally:
                await asyncio.sleep(pause_s)
            if response.status_code != 200:
                problem = f"HTTP {response.status_code}"
                break
            if page_is_complete(response.text):
                text = response.text
                break
            problem = "page cut off mid-response"
        if text is None:
            failed.append(f"{crawl} {pattern} page {page} ({problem})")
            continue
        # Written only once whole, so a rerun asks again for what failed.
        page_file.write_text(text, encoding="utf-8")
        lines += text.splitlines()
    return lines


# --- Search -----------------------------------------------------------------------

TAVILY_URL = "https://api.tavily.com/search"
# Measured on 10 searches a board: 41% of the companies found on Rippling and 25% on
# Pinpoint were new and live. Lever and Workday gave almost nothing new.
SEARCHABLE = ("rippling", "pinpoint")
_SEARCH_JOBS = (
    "registered nurse", "software engineer", "accountant", "warehouse associate", "teacher",
    "sales representative", "construction project manager", "restaurant manager",
    "marketing coordinator", "electrician", "medical assistant", "customer service",
    "mechanical engineer", "truck driver", "human resources", "dental hygienist",
    "therapist", "data analyst", "executive assistant", "security officer",
    "maintenance technician", "retail store manager", "product manager", "paralegal",
    "insurance agent", "physician", "machine operator", "social worker", "chef",
    "financial analyst", "graphic designer", "property manager", "caregiver",
    "business development", "IT support", "quality inspector", "fitness instructor",
    "scientist", "operations manager", "intern",
)
_SEARCH_PLACES = ("", "Texas", "California", "New York", "Florida", "Canada", "United Kingdom")
# Every job once before any place repeats, so a small N still spreads wide.
SEARCH_QUERIES = tuple(f"{job} jobs {place}".strip() for place in _SEARCH_PLACES for job in _SEARCH_JOBS)


async def search_slugs(client: httpx.AsyncClient, board: Board, count: int, key: str,
                       retry) -> tuple[set[str], str | None]:
    """(slugs found, why it stopped early or None). A refusal is a bad key or spent
    credits, so the rest would fail too."""
    found: set[str] = set()
    for query in SEARCH_QUERIES[:count]:
        try:
            response = await _get(client, TAVILY_URL, {}, retry, {"Authorization": f"Bearer {key}"},
                                  {"query": query, "include_domains": list(board.hosts), "max_results": 20})
        except httpx.HTTPError as exc:
            return found, type(exc).__name__
        if response.status_code != 200:
            return found, f"HTTP {response.status_code}"
        found |= {s for r in response.json().get("results", []) if (s := slug_from_url(board, r["url"]))}
    return found, None


# --- The live check -------------------------------------------------------------


async def check(client: httpx.AsyncClient, board: Board, slug: str, retry) -> tuple[str, int]:
    """(`admitted` | `empty` | `not_found` | `unverified`, open postings seen)."""
    try:
        response = await _get(client, board.check_url(slug), {}, retry, board.headers, board.body)
    except httpx.HTTPError:
        return "unverified", 0
    if response.status_code in (404, 410, 422):  # 422: Workday's "no such site"
        return "not_found", 0
    if response.status_code != 200:
        return "unverified", 0
    try:
        data = response.json()
    except ValueError:
        return "unverified", 0
    # Lever, Gem and Rippling answer a bare list; the others wrap it under one of these.
    postings = data if isinstance(data, list) else next(
        (data[k] for k in ("jobs", "data", "jobPostings", "result") if data.get(k)), [])
    return ("admitted", len(postings)) if postings else ("empty", 0)


async def check_all(
    client: httpx.AsyncClient, board: Board, slugs: list[str], retry, concurrency: int,
) -> dict[str, tuple[str, int]]:
    gate = asyncio.Semaphore(concurrency)

    async def one(slug: str) -> tuple[str, tuple[str, int]]:
        async with gate:
            return slug, await check(client, board, slug, retry)

    return dict(await asyncio.gather(*(one(s) for s in slugs)))


# --- The shipped lists ----------------------------------------------------------


def read_list(path: Path) -> list[str]:
    return json.loads(path.read_text(encoding="utf-8"))


def merge(path: Path, admitted: set[str]) -> int:
    """Union `admitted` into the list at `path`, keeping its line endings and
    trailing newline. Never removes a slug. Returns how many were added."""
    raw = path.read_bytes().decode("utf-8")
    existing = json.loads(raw)
    merged = sorted(set(existing) | admitted)
    added = len(merged) - len(set(existing))
    if not added:
        return 0
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = json.dumps(merged, indent=2).replace("\n", newline)
    if raw.endswith(("\n", "\r\n")):
        text += newline
    path.write_bytes(text.encode("utf-8"))
    return added


# --- Greenhouse dead slugs ------------------------------------------------------
#
# Greenhouse counts 404s against its 500-a-minute quota, so the sweep skips the slugs
# listed in GREENHOUSE_DEAD_FILENAME. This is the only writer of that list, and it
# recomputes it whole from a fresh check of every shipped slug: a slug that answers
# again comes off, and one whose check failed for another reason keeps its state.

DEAD_MAX_SHARE = 0.6  # more 404s than this is an outage, not dead boards; normal is ~33%


def recompute_dead(current: set[str], results: dict[str, str]) -> set[str]:
    """`results` maps slug -> `not_found` | `alive` | `unknown`."""
    return {s for s, k in results.items() if k == "not_found" or (k == "unknown" and s in current)}


def write_list(path: Path, slugs: set[str], newline: str) -> None:
    path.write_bytes((json.dumps(sorted(slugs), indent=2).replace("\n", newline) + newline).encode("utf-8"))


async def refresh_dead(write: bool, concurrency: int = 20) -> int:
    shipped_path = paths.SHIPPED_CONFIG / BOARDS["greenhouse"].filename
    dead_path = paths.SHIPPED_CONFIG / GREENHOUSE_DEAD_FILENAME
    slugs = read_list(shipped_path)
    current = set(read_list(dead_path)) if dead_path.exists() else set()
    done = 0

    async with build_client(30) as client:
        # The scraper's own 429 handling paces this to the quota (~19 min for 9.5k slugs).
        scraper = greenhouse.GreenhouseScraper(client, RateLimiter(concurrency, 0.0), fetch_questions=False)

        async def one(slug: str) -> tuple[str, str]:
            nonlocal done
            try:
                await scraper.fetch_all(slug)
                kind = "alive"
            except SlugNotFoundError:
                kind = "not_found"
            except Exception:  # noqa: BLE001 - timeout, block, 5xx: no evidence either way
                kind = "unknown"
            done += 1
            if done % 1000 == 0:
                print(f"  checked {done}/{len(slugs)}", flush=True)
            return slug, kind

        results = dict(await asyncio.gather(*(one(s) for s in slugs)))

    new = recompute_dead(current, results)
    counts = {k: sum(v == k for v in results.values()) for k in ("alive", "not_found", "unknown")}
    print(f"\ngreenhouse: {len(slugs)} checked — {counts['alive']} answered, "
          f"{counts['not_found']} not found, {counts['unknown']} unverified")
    print(f"  dead list: {len(current)} -> {len(new)} "
          f"({len(new - current)} added, {len(current - new)} came back)")
    if counts["not_found"] > DEAD_MAX_SHARE * len(slugs):
        print(f"  refusing to write: over {DEAD_MAX_SHARE:.0%} not found looks like an outage")
        return 1
    if write:
        raw = shipped_path.read_bytes().decode("utf-8")
        write_list(dead_path, new, "\r\n" if "\r\n" in raw else "\n")
        print(f"  wrote {len(new)} to {dead_path.name}")
    else:
        print("\nDry run: nothing written. Pass --write to replace the dead list.")
    return 0


# --- CLI ------------------------------------------------------------------------


def _parse_extra(values: list[str]) -> dict[str, list[Path]]:
    extra: dict[str, list[Path]] = {}
    for value in values:
        name, sep, file = value.partition("=")
        if not sep or name not in BOARDS:
            raise SystemExit(f"--extra takes BOARD=PATH with BOARD one of {', '.join(BOARDS)}: {value}")
        extra.setdefault(name, []).append(Path(file))
    return extra


async def run(args: argparse.Namespace) -> int:
    boards = [BOARDS[b] for b in args.boards]
    key = os.environ.get("TAVILY_API_KEY", "")
    if args.search:
        if any(b.name not in SEARCHABLE for b in boards):
            raise SystemExit(f"--search works for --boards {' '.join(SEARCHABLE)} only")
        if not key:
            raise SystemExit("--search needs a Tavily key in the TAVILY_API_KEY environment variable")
    extra = _parse_extra(args.extra)
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    cdx_retry = _retrying(args.cdx_attempts)
    check_retry = _retrying(3)
    failed: list[str] = []

    candidates: dict[str, set[str]] = {b.name: set() for b in boards}
    if args.crawls:
        async with build_client(180) as client:
            crawls = await newest_crawls(client, args.crawls, cdx_retry)
            print(f"Crawls: {', '.join(crawls)}")
            for board in boards:
                for crawl in crawls:
                    for pattern in board.cdx_patterns():
                        lines = await cdx_lines(client, crawl, pattern, cache, cdx_retry, failed)
                        candidates[board.name] |= slugs_from_cdx(board, lines)
    for board in boards:
        for file in extra.get(board.name, []):
            candidates[board.name] |= {s for raw in read_list(file) if (s := normalise(raw, board.slug_re))}

    status = 0
    async with build_client(30) as client:
        for board in boards if args.search else ():
            found, stopped = await search_slugs(client, board, args.search, key, check_retry)
            candidates[board.name] |= found
            print(f"{board.name}: search named {len(found)} companies"
                  + (f"; stopped early: {stopped}" if stopped else ""))
            status = 1 if stopped else status
        for board in boards:
            path = paths.SHIPPED_CONFIG / board.filename
            shipped = set(read_list(path))
            unshipped = candidates[board.name] - shipped
            rejected = sorted(s for s in unshipped if board.reject(s))
            new = sorted(unshipped - set(rejected))
            results = await check_all(client, board, new, check_retry, args.concurrency)
            by_kind: dict[str, list[tuple[str, int]]] = {}
            for slug, (kind, n) in results.items():
                by_kind.setdefault(kind, []).append((slug, n))
            admitted = sorted(by_kind.get("admitted", []), key=lambda x: (-x[1], x[0]))

            print(f"\n{board.name}: {len(candidates[board.name])} candidates, "
                  f"{len(candidates[board.name] & shipped)} already shipped, {len(new)} new")
            if rejected:
                print(f"  rejected    {len(rejected)}: {', '.join(rejected)}")
            for kind in ("admitted", "empty", "not_found", "unverified"):
                print(f"  {kind:<11} {len(by_kind.get(kind, []))}")
            if admitted:
                print(f"  open postings on admitted boards: {sum(n for _, n in admitted)}")
                print("  " + ", ".join(f"{s} ({n})" for s, n in admitted))
            if args.write and admitted:
                added = merge(path, {s for s, _ in admitted})
                print(f"  wrote {added} to {path.name}")

    if failed:
        status = 1
        print(f"\n{len(failed)} index request(s) failed; rerun to fetch just those:")
        for line in failed:
            print(f"  {line}")
    if not args.write:
        print("\nDry run: nothing written. Pass --write to merge the admitted slugs.")
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--boards", nargs="+", choices=list(BOARDS), default=list(BOARDS))
    parser.add_argument("--crawls", type=int, default=3,
                        help="newest N Common Crawl crawls to read; 0 checks --extra only")
    parser.add_argument("--extra", action="append", default=[], metavar="BOARD=PATH",
                        help="a JSON list of slugs to check as well; repeatable")
    parser.add_argument("--search", type=int, default=0, metavar="N",
                        help=f"also run N Tavily searches a board, {len(SEARCH_QUERIES)} at most "
                             "(rippling and pinpoint only; one credit each)")
    parser.add_argument("--write", action="store_true", help="merge admitted slugs into config/")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--cdx-attempts", type=int, default=6)
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    parser.add_argument("--refresh-dead", action="store_true",
                        help="re-check every shipped Greenhouse slug and recompute its dead list")
    args = parser.parse_args(argv)
    if args.refresh_dead:
        return asyncio.run(refresh_dead(args.write))
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
