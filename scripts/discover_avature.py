"""Add new Avature portals to `config/avature_tenants.json`, from Common Crawl.

A maintenance tool, never run by the engine; the sibling of `discover_eightfold.py`,
and it reuses `discover_slugs.py`'s index plumbing (paging, retries, the cut-off-page
check, the cache) and `discover_eightfold.py`'s add-only `merge`. Read those
docstrings first: every rule there holds here.

An Avature portal is a host **and a path**: `bloomberg.avature.net/careers`,
`tql.avature.net/en_US/TQLexternalcareers`. The path differs per employer, and
`/careers` answers 404 on Walmart, Target and Cisco, so it is read off the crawled
URLs (everything before `/SearchJobs`, `/JobDetail` …) and never guessed. One row:

    {"token": ..., "label": ..., "base": "https://<host>/<portal path>"}

Admission is the scraper's own request: `<base>/SearchJobs/` must list at least one
job that `handlers/avature.py` parses. Its final URL becomes `base`, so a tenant
that redirects to its vanity domain (`tql.avature.net` → `careers.tql.com`) is
asked there directly. Add only — nothing here removes a portal.

Coverage is `*.avature.net` only. Employers that serve Avature solely from their
own domain are not findable by host; `--extra` checks a JSON list of portal URLs
from any source through the same gate.

    python scripts/discover_avature.py                 # dry run: report only
    python scripts/discover_avature.py --write         # merge into config/
    python scripts/discover_avature.py --crawls 0 --extra portals.json
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discover_eightfold as de  # noqa: E402
import discover_slugs as ds  # noqa: E402
from hireshire import oracle_tenants, paths  # noqa: E402
from hireshire.direct import tenants  # noqa: E402
from hireshire.http_client import build_client  # noqa: E402
from hireshire.scrapers.direct import _HEADERS, _HANDLERS  # noqa: E402
from hireshire.scrapers.handlers import avature  # noqa: E402

PATTERN = "*.avature.net"
SUFFIX = ".avature.net"
CLASH_SUFFIX = "-avature"
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# The pages every Avature portal serves; the portal root is what precedes them.
_PORTAL_RE = re.compile(r"^(.*?)/(?:SearchJobs|JobDetail|ApplicationForm|ApplicationMethods)\b")
# Customers' sandbox / UAT copies (`sandboxbnc`, `uatashfieldhealthcare`) carry
# test postings, and employee-only boards (`/internalcareers`) are not for
# applicants. Rejected before the check, and only from new candidates.
_NONPROD = re.compile(r"^(?:sandbox|uat|test|demo|staging)")
_TITLE_RE = re.compile(r"<title[^>]*>\s*([^<]*?)\s*</title>", re.I | re.S)
# A portal's language variants (`/en_CA/x`, `/fr_CA/x`) list the same jobs.
_LOCALE_RE = re.compile(r"^/[a-z]{2}_[A-Z]{2}(?=/)")


def same_portal(base: str) -> str:
    parts = urlsplit(base)
    return f"{parts.hostname}{_LOCALE_RE.sub('', parts.path)}".lower()


def label_of(page: str) -> str | None:
    """The page title, unescaped, without the `Job Search |` prefix."""
    m = _TITLE_RE.search(page)
    title = html.unescape(m.group(1)).strip() if m else ""
    return title.rsplit("|", 1)[-1].strip() or None


def portal_of(url: str) -> str | None:
    """`https://<host><portal path>` for an Avature page URL, else None."""
    parts = urlsplit(url if "://" in url else f"https://{url}")
    host = (parts.hostname or "").lower()
    m = _PORTAL_RE.match(parts.path)
    return f"https://{host}{m.group(1).rstrip('/')}" if host and m else None


def reject(base: str) -> bool:
    parts = urlsplit(base)
    sub = (parts.hostname or "").removesuffix(SUFFIX).split(".")[-1]
    return bool(_NONPROD.match(sub)) or "internal" in parts.path.lower()


def candidates_from_cdx(lines: list[str]) -> collections.Counter:
    """portal base -> how many crawled URLs sit under it."""
    found: collections.Counter = collections.Counter()
    for line in lines:
        try:
            url = json.loads(line)["url"]
        except (ValueError, KeyError, TypeError):
            continue
        if (base := portal_of(url)):
            found[base] += 1
    return found


def token_for(base: str) -> str | None:
    """The subdomain on `avature.net`, else the vanity host's second-to-last label
    (`careers.tql.com` -> `tql`)."""
    host = urlsplit(base).hostname or ""
    labels = host.removesuffix(SUFFIX).split(".") if host.endswith(SUFFIX) else host.split(".")[-2:-1]
    token = (labels[-1] if labels else "").lower()
    return token if TOKEN_RE.fullmatch(token) else None


_RESULTS_RE = re.compile(r"(\d[\d,]*)\s*results")


async def check(client: httpx.AsyncClient, base: str, retry) -> tuple[str, dict | None, int]:
    """(`admitted` | `empty` | `not_found` | `unverified`, the row, open postings)."""
    try:
        response = await ds._get(client, f"{base}/SearchJobs/", {}, retry)
    except httpx.HTTPError:
        return "unverified", None, 0
    if response.status_code == 404:
        return "not_found", None, 0
    if response.status_code != 200:
        return "unverified", None, 0
    final = portal_of(str(response.url)) or base
    # The crawled `<tenant>.avature.net` names the employer better than its vanity host.
    token = token_for(base) or token_for(final)
    if token is None:
        return "unverified", None, 0
    tenant = avature.Tenant(token=token, label=token, base=final)
    jobs = avature.parse_rows(tenant, response.text, datetime.now(timezone.utc))
    if not jobs:
        return "empty", None, 0
    label = label_of(response.text) or token
    m = _RESULTS_RE.search(response.text)
    count = int(m.group(1).replace(",", "")) if m else len(jobs)
    return "admitted", {"token": token, "label": label, "base": final}, count


async def check_all(client, bases: list[str], retry, concurrency: int):
    gate = asyncio.Semaphore(concurrency)

    async def one(base: str):
        async with gate:
            return base, await check(client, base, retry)

    return dict(await asyncio.gather(*(one(b) for b in sorted(bases))))


def assign_tokens(admitted: list[tuple[dict, int]], taken: set[str],
                  slugs: set[str]) -> list[tuple[dict, int]]:
    """Unique tokens, busiest portal first. A slug-board clash gets `-avature`; a
    second portal on one employer gets its path's last segment as well."""
    out, seen = [], set(taken)
    for row, n in sorted(admitted, key=lambda x: (-x[1], x[0]["base"])):
        token = f"{row['token']}{CLASH_SUFFIX}" if row["token"] in slugs else row["token"]
        if token in seen:
            seg = re.sub(r"[^a-z0-9]+", "-", urlsplit(row["base"]).path.rsplit("/", 1)[-1].lower()).strip("-")
            token = f"{token}-{seg}" if seg else token
        if token in seen or not TOKEN_RE.fullmatch(token):
            continue
        seen.add(token)
        out.append(({**row, "token": token}, n))
    return out


async def run(args: argparse.Namespace) -> int:
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    cdx_retry = ds._retrying(args.cdx_attempts)
    failed: list[str] = []

    found: collections.Counter = collections.Counter()
    if args.crawls:
        async with build_client(180) as client:
            crawls = await ds.newest_crawls(client, args.crawls, cdx_retry)
            print(f"Crawls: {', '.join(crawls)}")
            for crawl in crawls:
                lines = await ds.cdx_lines(client, crawl, PATTERN, cache, cdx_retry, failed,
                                           pause_s=args.pause)
                found.update(candidates_from_cdx(lines))
    for file in args.extra:
        for raw in json.loads(Path(file).read_text(encoding="utf-8")):
            if (base := portal_of(str(raw))):
                found[base] += 1

    path = paths.SHIPPED_CONFIG / tenants.AVATURE_FILENAME
    shipped = tenants.entries(path, tenants.AVATURE_FIELDS)
    shipped_bases = {same_portal(e["base"]) for e in shipped}
    new = [b for b in found if same_portal(b) not in shipped_bases]
    rejected = sorted(b for b in new if reject(b))
    new = [b for b in new if b not in rejected]

    async with build_client(30) as client:
        client.headers.update(_HEADERS)
        results = await check_all(client, new, ds._retrying(3), args.concurrency)

    by_kind: dict[str, list] = {}
    for base, (kind, row, n) in results.items():
        by_kind.setdefault(kind, []).append((base, row, n))
    # Two crawled portals can redirect to one, or be one in two languages; keep one.
    unique: dict[str, tuple[dict, int]] = {}
    for _, row, n in by_kind.get("admitted", []):
        if row and same_portal(row["base"]) not in shipped_bases:
            unique.setdefault(same_portal(row["base"]), (row, n))
    taken = ({e["token"] for e in shipped} | set(tenants.tokens())
             | set(oracle_tenants.tokens()) | set(_HANDLERS))
    admitted = assign_tokens(list(unique.values()), taken, de.other_board_slugs())

    print(f"\navature: {len(found)} candidate portals, {len(found) - len(new) - len(rejected)} "
          f"already shipped, {len(new)} new")
    if rejected:
        print(f"  rejected    {len(rejected)}: {', '.join(rejected)}")
    for kind in ("admitted", "empty", "not_found", "unverified"):
        print(f"  {kind:<11} {len(by_kind.get(kind, []))}")
    if admitted:
        print(f"  open postings on admitted portals: {sum(n for _, n in admitted)}")
        for row, n in admitted:
            print(f"    {row['token']:<28} {n:>6}  {row['label']}  ({row['base']})")
    if args.write and admitted:
        added = de.merge(path, [r for r, _ in admitted])
        print(f"  wrote {added} to {path.name}")

    status = 0
    if failed:
        status = 1
        print(f"\n{len(failed)} index request(s) failed; rerun to fetch just those:")
        for line in failed:
            print(f"  {line}")
    if not args.write:
        print("\nDry run: nothing written. Pass --write to merge the admitted portals.")
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--crawls", type=int, default=3,
                        help="newest crawls to read; 0 checks only --extra")
    parser.add_argument("--extra", action="append", default=[],
                        help="JSON list of portal URLs to check as well")
    parser.add_argument("--write", action="store_true",
                        help=f"merge admitted portals into config/{tenants.AVATURE_FILENAME}")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--pause", type=float, default=5.0,
                        help="seconds between index requests; the index blocks hard users")
    parser.add_argument("--cdx-attempts", type=int, default=6)
    parser.add_argument("--cache-dir", default=str(ds.DEFAULT_CACHE))
    # Labels are employers' own titles (Québec, Dubai); a Windows console is cp1252.
    sys.stdout.reconfigure(errors="replace")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
