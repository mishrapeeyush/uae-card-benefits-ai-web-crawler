"""
Serper enrichment — post-hydration step for the scraper.

The LLM extractor rarely returns coordinates and sometimes misses the
merchant logo. After Stage 2 finishes, we look each merchant up on Google
via Serper (places + images APIs) and backfill:

  - benefit_latitude / benefit_longitude   when both are 0
  - merchant_image_url                     when empty

Results are cached by lowercased merchant so 50 dining offers from the
same restaurant cost exactly 1 places + 1 images API call.

Drop-in usage from scrap.py:

    from serper import enrich_records
    records = await enrich_records(records, api_key=os.environ["SERPER_API_KEY"],
                                   log_fn=log)

Activation is gated on SERPER_API_KEY env var (or an explicit api_key
arg). Pass api_key="" / None to skip enrichment cleanly.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Optional

import requests

# Load .env so SERPER_API_KEY is available whether this module is imported
# from api.py / scrap.py (already loaded) or invoked standalone. Silently
# no-ops if python-dotenv isn't installed.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


__all__ = ["enrich_records", "places_lookup", "image_lookup",
           "clean_title", "get_api_key"]


# ---- Image-host blocklist -----------------------------------------------
#
# Hosts that Serper Images returns but that are NEVER what we want for a
# merchant logo / hero image:
#  - document hosts (Scribd, SlideShare, Academia) → PDF page previews
#  - social media → user-uploaded irrelevant photos
#  - encyclopedia / news → editorial photos, not branding
#  - bug-tracker / aggregator hosts → random uploads
# When the first Serper result is from one of these, fall through to the
# next result; if none of the top results are clean, return None.

_BAD_IMAGE_HOSTS = (
    "scribdassets.com", "scribd.com",
    "slideshare.net", "slidesharecdn.com",
    "academia.edu", "academia-photos.com",
    "researchgate.net",
    "pinterest.com", "pinimg.com",
    "youtube.com", "ytimg.com",
    "wikipedia.org", "wikimedia.org", "wikimediafoundation.org",
    "twitter.com", "x.com", "twimg.com",
    "facebook.com", "fbsbx.com", "fbcdn.net",
    "linkedin.com", "licdn.com",
    "instagram.com", "cdninstagram.com",
    "tiktok.com", "tiktokcdn.com",
    "reddit.com", "redd.it",
    "tumblr.com",
    "medium.com",
    "quora.com", "quoracdn.net",
    "imgur.com",
    "flickr.com", "staticflickr.com",
    "github.com",
)


def _is_bad_image_host(url: str) -> bool:
    if not url:
        return True
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).netloc or "").lower()
        if not host:
            return True
        return any(host == bad or host.endswith("." + bad) or host.endswith(bad)
                   for bad in _BAD_IMAGE_HOSTS)
    except Exception:
        return True


# ---- Self-referential merchant detection --------------------------------
#
# When the "merchant" on a benefit is the bank / program itself (e.g.
# benefit_type="points" earned on the bank's own card), Places lookups
# return one random branch and Images lookups return generic bank-logo
# pages from PDF directories. Both pollute the record. Detect when the
# merchant text and the source-URL hostname are the same entity, and
# skip Serper entirely for those records.

def _is_self_referential(merchant: str, source_url: str) -> bool:
    """True when the merchant *is* the website it was scraped from —
    indicates a bank/program-level benefit (no specific outlet) where
    geocoding and image search produce meaningless results."""
    if not merchant or not source_url:
        return False
    try:
        from urllib.parse import urlparse
        host = (urlparse(source_url).netloc or "").lower().replace("www.", "")
        if not host:
            return False
        # Use the leftmost domain label only — "mashreqalislami.com" → "mashreqalislami"
        host_short = host.split(".")[0]
        m_clean = re.sub(r"[^a-z0-9]", "", merchant.lower())
        d_clean = re.sub(r"[^a-z0-9]", "", host_short)
        if len(m_clean) < 4 or len(d_clean) < 4:
            return False
        return m_clean in d_clean or d_clean in m_clean
    except Exception:
        return False


def get_api_key() -> str:
    """Convenience reader. Returns SERPER_API_KEY from env (after .env load)
    or empty string. Use this from callers so they don't each have to
    re-import dotenv."""
    return os.environ.get("SERPER_API_KEY", "").strip()


# ---- Title cleanup -------------------------------------------------------
#
# Strips offer-y leaders ("Dine at …", "25% off at …") so the IMAGE query
# becomes the bare 'venue + merchant' rather than 'Dine at venue + merchant'
# which biases Google toward stock food photos. Port of the original JS
# cleanTitle().

_TITLE_STRIP_PATTERNS = [
    r"^\s*(dine|stay|shop|book|relax|enjoy|save|get)\s+at\s+",
    r"^\s*\d+(\.\d+)?\s*%\s*(off|discount|cashback)\s+(at|on)\s+",
    r"^\s*(save|spend|earn|up\s+to)\s+.*?\s+(at|on)\s+",
    r"^\s*special\s+(rate|offer|price)\s+.*?\s+(at|on)\s+",
    r"^\s*(complimentary|free)\s+.*?\s+(at|on)\s+",
]


def clean_title(title: Optional[str]) -> str:
    if not title:
        return ""
    out = title
    for p in _TITLE_STRIP_PATTERNS:
        out = re.sub(p, "", out, flags=re.IGNORECASE)
    return out.strip()


# ---- Low-level single-call helpers --------------------------------------
#
# These are thin sync wrappers around Serper. The async layer below uses
# asyncio.to_thread so we never block the event loop.

_PLACES_URL = "https://google.serper.dev/places"
_IMAGES_URL = "https://google.serper.dev/images"


def places_lookup(merchant: str, location: str, api_key: str,
                  timeout: float = 15.0) -> Optional[dict]:
    """Return {latitude, longitude, address} for the first Places hit,
    or None on miss / failure."""
    if not merchant or not api_key:
        return None
    q = f"{merchant}, {location}".strip(", ").strip() if location else merchant
    try:
        r = requests.post(
            _PLACES_URL,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json={"q": q},
            timeout=timeout,
        )
        r.raise_for_status()
        places = (r.json() or {}).get("places") or []
        if not places:
            return None
        p = places[0]
        return {
            "latitude":  p.get("latitude"),
            "longitude": p.get("longitude"),
            "address":   p.get("address"),
        }
    except Exception:
        return None


def image_lookup(merchant: str, title: str, api_key: str,
                 timeout: float = 15.0, max_candidates: int = 10) -> Optional[str]:
    """Return the first acceptable Images hit's `imageUrl` (full-size —
    explicitly NOT `thumbnailUrl`). Walks past results from blocked hosts
    (Scribd, SlideShare, social media, etc.) and falls through if none
    of the top `max_candidates` are clean. None on miss / failure."""
    if not merchant or not api_key:
        return None
    cleaned = clean_title(title)
    q = f"{cleaned} {merchant}".strip() if cleaned else merchant
    try:
        r = requests.post(
            _IMAGES_URL,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json={"q": q},
            timeout=timeout,
        )
        r.raise_for_status()
        images = (r.json() or {}).get("images") or []
        for img in images[:max_candidates]:
            url = (img or {}).get("imageUrl")
            if url and not _is_bad_image_host(url):
                return url
        return None
    except Exception:
        return None


# ---- High-level batch enrichment ----------------------------------------

def _needs_geo(rec: dict) -> bool:
    return (float(rec.get("benefit_latitude")  or 0) == 0
            and float(rec.get("benefit_longitude") or 0) == 0
            and bool((rec.get("merchant") or "").strip()))


def _needs_img(rec: dict) -> bool:
    return (not (rec.get("merchant_image_url") or "").strip()
            and bool((rec.get("merchant") or "").strip()))


async def enrich_records(records: list[dict],
                         *,
                         api_key: Optional[str],
                         log_fn: Any = print,
                         max_concurrency: int = 8) -> list[dict]:
    """
    Backfill benefit_latitude/longitude + merchant_image_url on each
    hydrated record in-place. Returns the same list (for chaining).

    api_key=None or "" → no-op (logs a skip line and returns unchanged).

    Concurrency: at most `max_concurrency` Serper requests in flight at
    once. Places + Images for the SAME record fire in parallel.

    Cache layout:
      places_cache: (merchant_lc, location_lc) -> {lat, lon, address}
      images_cache: merchant_lc                -> imageUrl
    """
    if not api_key:
        log_fn("  ⏭ Serper enrichment skipped (no api_key)")
        return records
    if not records:
        return records

    sem = asyncio.Semaphore(max_concurrency)
    # Cache stores asyncio.Future per key — the FIRST coroutine to ask
    # for a key creates the future and runs the API call; concurrent
    # lookups for the same key await that same future. Prevents the
    # thundering-herd problem where 50 same-merchant coroutines all miss
    # the cache simultaneously and each make their own API call.
    places_cache: dict[tuple, asyncio.Future] = {}
    images_cache: dict[str, asyncio.Future]   = {}
    cache_lock = asyncio.Lock()
    api_calls   = {"places": 0, "images": 0}
    cache_hits  = {"places": 0, "images": 0}

    geo_needed = sum(1 for r in records if _needs_geo(r))
    img_needed = sum(1 for r in records if _needs_img(r))
    log_fn(f"  🌍 Serper enrichment starting — "
           f"{geo_needed} need geo, {img_needed} need image "
           f"(of {len(records)})")

    async def get_places(merchant: str, location: str):
        key = ((merchant or "").lower().strip(),
               (location or "").lower().strip())
        async with cache_lock:
            fut = places_cache.get(key)
            if fut is None:
                fut = asyncio.get_event_loop().create_future()
                places_cache[key] = fut
                first = True
            else:
                first = False
                cache_hits["places"] += 1
        if first:
            try:
                async with sem:
                    res = await asyncio.to_thread(
                        places_lookup, merchant, location, api_key,
                    )
                api_calls["places"] += 1
                fut.set_result(res)
            except Exception as e:
                fut.set_exception(e)
                raise
        return await fut

    async def get_image(merchant: str, title: str):
        key = (merchant or "").lower().strip()
        async with cache_lock:
            fut = images_cache.get(key)
            if fut is None:
                fut = asyncio.get_event_loop().create_future()
                images_cache[key] = fut
                first = True
            else:
                first = False
                cache_hits["images"] += 1
        if first:
            try:
                async with sem:
                    res = await asyncio.to_thread(
                        image_lookup, merchant, title, api_key,
                    )
                api_calls["images"] += 1
                fut.set_result(res)
            except Exception as e:
                fut.set_exception(e)
                raise
        return await fut

    self_ref_skipped = [0]   # boxed counter for closure mutation
    async def enrich_one(rec: dict):
        merchant = (rec.get("merchant") or "").strip()
        if not merchant:
            return

        # Bank- / program-level benefits — the merchant IS the website.
        # Geocoding one of its branches and pulling a random image of
        # the bank's logo pollutes the record. Skip Serper entirely.
        if _is_self_referential(merchant, rec.get("source_url") or ""):
            self_ref_skipped[0] += 1
            return

        coros = {}
        if _needs_geo(rec):
            coros["geo"] = get_places(merchant, rec.get("location") or "")
        if _needs_img(rec):
            coros["img"] = get_image(merchant, rec.get("title") or "")

        if not coros:
            return

        # Fire both calls for this record concurrently.
        for kind, coro in zip(coros.keys(),
                              await asyncio.gather(*coros.values(),
                                                   return_exceptions=True)):
            res = coro
            if isinstance(res, Exception):
                continue
            if kind == "geo" and isinstance(res, dict):
                lat, lon = res.get("latitude"), res.get("longitude")
                if lat is not None and lon is not None:
                    rec["benefit_latitude"]  = float(lat)
                    rec["benefit_longitude"] = float(lon)
            elif kind == "img" and isinstance(res, str) and res:
                rec["merchant_image_url"] = res

    await asyncio.gather(*(enrich_one(r) for r in records),
                         return_exceptions=False)

    geo_filled = sum(1 for r in records
                     if float(r.get("benefit_latitude") or 0) != 0)
    img_filled = sum(1 for r in records
                     if (r.get("merchant_image_url") or "").strip())
    log_fn(f"  🌍 Serper done — "
           f"geo: {geo_filled}/{len(records)} "
           f"(API: {api_calls['places']}, cache hit: {cache_hits['places']}) · "
           f"image: {img_filled}/{len(records)} "
           f"(API: {api_calls['images']}, cache hit: {cache_hits['images']}) · "
           f"self-ref skipped: {self_ref_skipped[0]}")
    return records
