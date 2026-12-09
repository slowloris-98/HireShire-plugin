"""Pull LinkedIn Ad Library ads for hiring keywords and keep the ones actually
hiring an AI builder / AI engineer.

LinkedIn's keyword search is AND-with-stemming over the whole ad (body, poster's
headline, linked article title), so it over-matches; the real filter runs here on
the ad body only.

"Last hour": the library has no hour filter, cards carry no timestamp, and ads
are indexed with a delay of days. So each run pages newest -> oldest back to
--lookback-hours (by the sort time in the pagination token) and reports only ads
it has never seen. Run it hourly and each run is "the ads that appeared in the
last hour".

    python scripts/linkedin_ads.py                       # default queries
    python scripts/linkedin_ads.py -q "hiring ai builder" -q "hiring ml engineer"

Writes to DATA/linkedin_ads/ (or --out): matches.csv (appended), ads.jsonl (every
new ad with its verdict, for checking misses), seen.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hireshire import paths  # noqa: E402

BASE = "https://www.linkedin.com/ad-library"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DEFAULT_QUERIES = ["hiring ai builder", "hiring ai engineer"]

# bare "hire" is left out: it is mostly vendor pitches ("Hire engineers in Asia...")
HIRING = re.compile(r"\bhiring\b|\bwe['’]?re looking for\b|\bjoin (?:our|the) team\b|\bopen roles?\b", re.I)
# engineer may have two words between ("AI-Native Product Engineer"); builder must be
# adjacent, since "AI website builder" / "AI-native builder" are products, not roles
_AI = r"\b(?:AI|ML|Gen ?AI|LLM|machine learning)"
ROLE = re.compile(
    rf"{_AI}(?:[\s/-]+[\w-]+){{0,2}}?[\s/-]+engineers?\b|{_AI}[\s/-]+builders?\b",
    re.I,
)
NEAR = 300  # chars between "hiring" and the role; further apart is usually two unrelated sentences


def classify(text: str) -> tuple[str, str] | None:
    """(hiring snippet, role) when the text hires for an AI builder/engineer, else None."""
    roles = list(ROLE.finditer(text))
    for h in HIRING.finditer(text):
        for r in roles:
            if abs(r.start() - h.start()) <= NEAR:
                lo, hi = min(h.start(), r.start()), max(h.end(), r.end())
                return " ".join(text[max(0, lo - 40):hi + 40].split()), r.group(0)
    return None


def parse_page(html: str) -> tuple[list[str], str | None, bool]:
    """Ad ids in page order, next pagination token, isLastPage."""
    ids = list(dict.fromkeys(re.findall(r"/ad-library/detail/(\d+)", html)))
    m = re.search(r'id="paginationMetadata"[^>]*><!--(.*?)-->', html, re.S)
    meta = json.loads(m.group(1)) if m else {"isLastPage": True}
    return ids, meta.get("paginationToken"), bool(meta.get("isLastPage"))


def token_ms(token: str) -> int:
    return int(token.rsplit("-", 1)[1])


def parse_detail(ad_id: str, html: str) -> dict:
    s = BeautifulSoup(html, "lxml")

    def text(sel: str) -> str:
        el = s.select_one(sel)
        return el.get_text(" ", strip=True) if el else ""

    body = "\n".join(filter(None, [
        text(".commentary__content"),
        text(".sponsored-content-headline h2"),
        text(".sponsored-content-headline__description"),
    ]))
    poster = s.select_one("a.font-bold")
    payer = text(".about-ad__paying-entity").removeprefix("Paid for by ").strip()
    return {
        "ad_id": ad_id,
        "url": f"{BASE}/detail/{ad_id}",
        # some posters have no profile link; the payer is the next best name
        "advertiser": poster.get_text(" ", strip=True) if poster else payer,
        "paid_for_by": payer,
        "ran": text(".about-ad__availability-duration"),
        "text": body,
    }


def get(client: httpx.Client, url: str, params: dict, delay: float) -> str:
    """GET with polite pacing; backs off on 429 (LinkedIn throttles after a few fast hits)."""
    for wait in (60, 120, 240, 480):
        time.sleep(delay)
        r = client.get(url, params=params)
        if r.status_code != 429:
            r.raise_for_status()
            return r.text
        print(f"  429, sleeping {wait}s", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError(f"still rate-limited: {url}")


def search_ids(client, query: str, cutoff_ms: int, delay: float, max_pages: int) -> list[str]:
    ids, page = [], 0
    html = get(client, f"{BASE}/search", {"keyword": query}, delay)
    while True:
        page_ids, token, last = parse_page(html)
        ids += page_ids
        page += 1
        if last or not token or token_ms(token) < cutoff_ms or page >= max_pages:
            return ids
        html = get(client, f"{BASE}/searchPaginationFragment",
                   {"keyword": query, "paginationToken": token}, delay)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-q", "--query", action="append", help=f"repeatable; default {DEFAULT_QUERIES}")
    ap.add_argument("--lookback-hours", type=float, default=168,
                    help="page back this far by sort time (covers indexing lag); default 168")
    ap.add_argument("--max-pages", type=int, default=20, help="per query, 24 ads a page")
    ap.add_argument("--delay", type=float, default=4.0, help="seconds between requests")
    ap.add_argument("--out", type=Path, default=paths.DATA / "linkedin_ads")
    a = ap.parse_args(argv)
    sys.stderr.reconfigure(errors="replace")  # Windows cp1252 consoles choke on emoji in names

    a.out.mkdir(parents=True, exist_ok=True)
    seen_path = a.out / "seen.json"
    seen = set(json.loads(seen_path.read_text())) if seen_path.exists() else set()
    cutoff = int((time.time() - a.lookback_hours * 3600) * 1000)

    with httpx.Client(headers={"User-Agent": UA}, timeout=30, follow_redirects=True) as client:
        ids: list[str] = []
        for q in a.query or DEFAULT_QUERIES:
            found = search_ids(client, q, cutoff, a.delay, a.max_pages)
            print(f"{q!r}: {len(found)} ads in window", file=sys.stderr)
            ids += found
        new = [i for i in dict.fromkeys(ids) if i not in seen]
        print(f"{len(new)} new since last run", file=sys.stderr)

        csv_path = a.out / "matches.csv"
        fresh_csv = not csv_path.exists()
        hits = 0
        with open(csv_path, "a", newline="", encoding="utf-8") as cf, \
                open(a.out / "ads.jsonl", "a", encoding="utf-8") as jf:
            w = csv.writer(cf)
            if fresh_csv:
                w.writerow(["fetched_at", "ad_id", "url", "advertiser", "paid_for_by", "ran", "role", "snippet"])
            for ad_id in new:
                ad = parse_detail(ad_id, get(client, f"{BASE}/detail/{ad_id}", {}, a.delay))
                verdict = classify(ad["text"])
                ad["match"] = bool(verdict)
                jf.write(json.dumps(ad, ensure_ascii=False) + "\n")
                if verdict:
                    hits += 1
                    w.writerow([time.strftime("%Y-%m-%d %H:%M"), ad_id, ad["url"], ad["advertiser"],
                                ad["paid_for_by"], ad["ran"], verdict[1], verdict[0]])
                    print(f"  MATCH {ad['advertiser']}: {verdict[1]} — {ad['url']}", file=sys.stderr)
                # seen only after the detail is stored, so a crash mid-run refetches next time
                seen.add(ad_id)
                seen_path.write_text(json.dumps(sorted(seen)))
                cf.flush()
                jf.flush()

    print(f"{hits} matching ads -> {csv_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
