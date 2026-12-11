"""LinkedIn Ad Library as a sweep source.

Off unless `settings.linkedin_ad_queries` lists search phrases. Each sweep pages each
phrase newest -> oldest and handles every ad the database has not seen:

- an ad linking (via lnkd.in) to a job on a board we already scrape becomes that job,
  fetched with the board's own scraper so its `(board_token, job_id)` is exactly what
  a scrape writes — dedup is the existing `postings` upsert, and the matcher queue
  takes it from there;
- any other ad is kept for the dashboard's "LinkedIn ads and posts" tab only when its
  text hires for one of the user's roles and is not an agency/vendor pitch.

LinkedIn's keyword search is AND-with-stemming over the whole ad (body, poster's
headline, linked article title), so it over-matches; `classify` is the real filter.
The library has no hour filter and indexes ads days late, so "new" means "not in the
database yet", looking back the larger of `max_age_hours` and a week.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from html import unescape

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE = "https://www.linkedin.com/ad-library"
# LinkedIn serves the library to browser user agents; the sweep's own UA is not one
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DELAY_S = 12.0  # LinkedIn blocks the address after a burst; the sweep is long, so go slow
MAX_PAGES = 3  # per phrase, 24 ads a page; caps the first run, later ones stop at seen ads
MIN_LOOKBACK_H = 168  # indexing lag is days

# bare "hire" is left out: it is mostly vendor pitches ("Hire engineers in Asia...")
HIRING = re.compile(r"\bhiring\b|\bwe['’]?re looking for\b|\bjoin (?:our|the) team\b|\bopen roles?\b", re.I)
# engineer may have two words between ("AI-Native Product Engineer"); builder must be
# adjacent, since "AI website builder" / "AI-native builder" are products, not roles
_AI = r"\b(?:AI|ML|Gen ?AI|LLM|machine learning)"
AI_ROLE = re.compile(
    rf"{_AI}(?:[\s/-]+[\w-]+){{0,2}}?[\s/-]+engineers?\b|{_AI}[\s/-]+builders?\b",
    re.I,
)
# staffing, outsourcing and sales pitches aimed at companies that hire, and job seekers
AGENCY = re.compile(
    r"\bfor (?:our|your) clients?\b|\bstaffing\b|\brecruit(?:ment|ing) (?:agency|firm)\b"
    r"|\bhire (?:them|top|our|vetted|pre-vetted|dedicated)\b|\bon contract\b|\boutsourc"
    r"|\bplacements?\b|\byour team\b|\bi['’]?m (?:looking|seeking|open)\b|\bopen to work\b",
    re.I,
)
NEAR = 300  # chars between "hiring" and the role; further apart is usually two unrelated sentences

# board -> host pattern whose group is the slug. Only boards whose scraper can fetch
# the job back, so the posting dedups against a scrape of the same employer.
BOARD_LINKS = {
    "greenhouse": re.compile(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)", re.I),
    "lever": re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)", re.I),
    "gem": re.compile(r"jobs\.gem\.com/([\w-]+)", re.I),
    "pinpoint": re.compile(r"//([\w-]+)\.pinpointhq\.com", re.I),
}


def role_pattern(keywords: list[str]) -> re.Pattern:
    """The user's title keywords, whole words; the AI roles when setup wrote none."""
    kws = [k.strip() for k in keywords if k.strip()]
    if not kws:
        return AI_ROLE
    return re.compile(r"\b(?:" + "|".join(map(re.escape, kws)) + r")s?\b", re.I)


def classify(text: str, role: re.Pattern = AI_ROLE) -> tuple[str, str] | None:
    """(hiring snippet, role) when the text hires for a role, else None."""
    if AGENCY.search(text):
        return None
    roles = list(role.finditer(text))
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
    links = [a["href"] for a in s.select("a[href]")
             if a["href"].startswith(("https://lnkd.in/", "http://lnkd.in/"))]
    return {
        "ad_id": ad_id,
        "url": f"{BASE}/detail/{ad_id}",
        # some posters have no profile link; the payer is the next best name
        "advertiser": poster.get_text(" ", strip=True) if poster else payer,
        "ran": text(".about-ad__availability-duration"),
        "text": body,
        "short_links": list(dict.fromkeys(links)),
    }


def interstitial_target(html: str) -> str | None:
    """lnkd.in answers 200 with a "you're leaving LinkedIn" page, not a redirect."""
    for href in re.findall(r'data-tracking-will-navigate href="([^"]+)"', html):
        if "linkedin.com" not in href:
            return unescape(href)
    return None


def board_of(link: str) -> tuple[str, str] | None:
    for board, pat in BOARD_LINKS.items():
        m = pat.search(link)
        if m:
            return board, m.group(1).lower()
    return None


def job_in(jobs, link: str):
    """The scraped job the link names: its id as a whole path/query segment."""
    for j in jobs:
        if re.search(rf"(?<![\w-]){re.escape(j.job_id)}(?![\w-])", link):
            return j
    return None


class Blocked(Exception):
    """LinkedIn is refusing this address. Stop until the next sweep: retrying into the
    block is what keeps it going (observed: dropped connections, then 403s)."""


async def _get(client, url: str, params: dict | None = None) -> str:
    await asyncio.sleep(DELAY_S)
    try:
        r = await client.get(url, params=params, headers={"User-Agent": UA})
    except httpx.TransportError as exc:
        raise Blocked(type(exc).__name__) from exc
    if r.status_code in (403, 429, 999):
        raise Blocked(f"HTTP {r.status_code}")
    r.raise_for_status()
    return r.text


async def _search(client, query: str, cutoff_ms: int, seen: set[str]) -> list[str]:
    ids: list[str] = []
    html = await _get(client, f"{BASE}/search", {"keyword": query})
    for page in range(1, MAX_PAGES + 1):
        page_ids, token, last = parse_page(html)
        ids += page_ids
        # newest first: a page with nothing unseen means everything older is seen too
        if (page == MAX_PAGES or last or not token or token_ms(token) < cutoff_ms
                or not set(page_ids) - seen):
            break
        html = await _get(client, f"{BASE}/searchPaginationFragment",
                          {"keyword": query, "paginationToken": token})
    return ids


async def run(*, client, db, run_id: str, queries: list[str], lookback_h: float,
              scrapers: dict, known_slugs: dict, keep, out_queue, role: re.Pattern) -> int:
    """One sweep's worth of ads. Returns how many ads became jobs.

    `scrapers` maps board -> scraper; `known_slugs` maps (board, slug.lower()) -> the
    token the slug list spells, so the job lands on the scraped posting's key;
    `keep(job)` is the scrape's location gate.
    """
    cutoff_ms = int((datetime.now(timezone.utc).timestamp()
                     - max(lookback_h, MIN_LOOKBACK_H) * 3600) * 1000)
    seen = await asyncio.to_thread(db.ad_ids)
    logger.info("LinkedIn ads: %d phrases", len(queries))
    jobs_found = handled = 0
    try:
        for q in queries:  # phrase by phrase, so a block keeps what earlier phrases saved
            for ad_id in dict.fromkeys(await _search(client, q, cutoff_ms, seen)):
                if ad_id in seen:
                    continue
                seen.add(ad_id)
                handled += 1
                jobs_found += await _handle(client, db, run_id, ad_id, scrapers,
                                            known_slugs, keep, out_queue, role)
    except Blocked as exc:
        logger.warning("LinkedIn ads: blocked (%s) — stopping until next sweep", exc)
    logger.info("LinkedIn ads: %d new, %d jobs", handled, jobs_found)
    return jobs_found


async def _handle(client, db, run_id, ad_id, scrapers, known_slugs, keep, out_queue,
                  role) -> int:
    """Open one ad and file it: a job on a scraped board, or a row for the ads tab."""
    try:
        ad = parse_detail(ad_id, await _get(client, f"{BASE}/detail/{ad_id}"))
        link, job = None, None
        for short in ad["short_links"]:
            target = interstitial_target(await _get(client, short))
            hit = board_of(target) if target else None
            if not hit or hit[0] not in scrapers:
                link = link or target
                continue
            board, slug = hit
            token = known_slugs.get((board, slug), slug)
            job = job_in(await scrapers[board].fetch_all(token), target)
            link = target
            if job:
                break
        verdict, kept = None, bool(job and keep(job))
        if kept:
            await asyncio.to_thread(db.insert_jobs, run_id, [job])
            if out_queue is not None:
                await out_queue.put((job.board_token, [job]))
        elif not job:
            verdict = classify(ad["text"], role)
        await asyncio.to_thread(db.insert_ad, {
            **ad, "run_id": run_id, "link": link,
            "role": verdict[1] if verdict else None,
            "job_id": job.job_id if job else None,
        })
        return int(kept)
    except Blocked:
        raise
    except Exception:  # noqa: BLE001 — no row written, so the next sweep retries it
        logger.warning("LinkedIn ad %s failed", ad_id, exc_info=True)
        return 0
