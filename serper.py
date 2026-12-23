"""
Serper enrichment — post-hydration step for the scraper.

The LLM extractor rarely returns coordinates. After Stage 2 finishes, we
look each merchant up on Google via Serper (places API) and backfill:

  - benefit_latitude / benefit_longitude   when both are 0

Images are no longer backfilled here (see imagecheck.py).

Results are cached by lowercased (merchant, location) so 50 dining offers
from the same restaurant cost exactly 1 places API call.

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


__all__ = ["enrich_records", "places_lookup",
           "clean_title", "get_api_key"]


# ---- Self-referential merchant detection --------------------------------
#
# When the "merchant" on a benefit is the bank / program itself (e.g.
# benefit_type="points" earned on the bank's own card), Places lookups
# return one random branch, which pollutes the record. Detect when the
# merchant text and the source-URL hostname are the same entity, and
# skip Serper entirely for those records.

def _is_self_referential(merchant: str, source_url: str) -> bool:
    """True when the merchant *is* the website it was scraped from —
    indicates a bank/program-level benefit (no specific outlet) where
    geocoding produces meaningless results."""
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


def _needs_geo(rec: dict) -> bool:
    return (float(rec.get("benefit_latitude")  or 0) == 0
            and float(rec.get("benefit_longitude") or 0) == 0
            and bool((rec.get("merchant") or "").strip()))


async def enrich_records(records: list[dict],
                         *,
                         api_key: Optional[str],
                         log_fn: Any = print,
                         max_concurrency: int = 8) -> list[dict]:
    """
    Backfill benefit_latitude/longitude on each
    hydrated record in-place. Returns the same list (for chaining).

    api_key=None or "" → no-op (logs a skip line and returns unchanged).

    Concurrency: at most `max_concurrency` Serper requests in flight at
    once.

    Cache layout:
      places_cache: (merchant_lc, location_lc) -> {lat, lon, address}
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
    cache_lock = asyncio.Lock()
    api_calls   = {"places": 0}
    cache_hits  = {"places": 0}

    geo_needed = sum(1 for r in records if _needs_geo(r))
    log_fn(f"  🌍 Serper enrichment starting — "
           f"{geo_needed} need geo "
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

    self_ref_skipped = [0]   # boxed counter for closure mutation
    async def enrich_one(rec: dict):
        merchant = (rec.get("merchant") or "").strip()
        if not merchant:
            return

        # Bank- / program-level benefits — the merchant IS the website.
        # Geocoding one of its branches pollutes the record. Skip Serper.
        if _is_self_referential(merchant, rec.get("source_url") or ""):
            self_ref_skipped[0] += 1
            return

        coros = {}
        if _needs_geo(rec):
            coros["geo"] = get_places(merchant, rec.get("location") or "")

        if not coros:
            return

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

    await asyncio.gather(*(enrich_one(r) for r in records),
                         return_exceptions=False)

    geo_filled = sum(1 for r in records
                     if float(r.get("benefit_latitude") or 0) != 0)
    log_fn(f"  🌍 Serper done — "
           f"geo: {geo_filled}/{len(records)} "
           f"(API: {api_calls['places']}, cache hit: {cache_hits['places']}) · "
           f"self-ref skipped: {self_ref_skipped[0]}")
    return records
