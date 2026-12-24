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
import unicodedata
from difflib import SequenceMatcher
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

_CARD_NETWORKS = frozenset({"visa", "mastercard", "amex", "americanexpress"})


def _is_self_referential(merchant: str, source_url: str) -> bool:
    """True when the merchant *is* the website it was scraped from —
    indicates a bank/program-level benefit (no specific outlet) where
    geocoding produces meaningless results."""
    if not merchant or not source_url:
        return False
    try:
        from urllib.parse import urlparse
        labels = (urlparse(source_url).netloc or "").lower().split(".")
        def bare_name(text):
            squashed = re.sub(r"[^a-z0-9]", "", text.lower())
            return squashed, re.sub(r"(alislami|islamic|bank|uae)", "", squashed)
        if re.sub(r"[^a-z]", "", merchant.lower()) in _CARD_NETWORKS:
            return True
        m_full, m_bare = bare_name(merchant)
        for label in labels:
            d_full, d_bare = bare_name(label)
            if len(m_full) >= 3 and (m_full in (d_full, d_bare)
                                     or (len(m_bare) >= 3 and m_bare == d_bare)):
                return True
        return False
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
                  timeout: float = 15.0) -> Optional[list]:
    """Return the Places candidates for a merchant, or None on failure."""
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
        return (r.json() or {}).get("places") or []
    except Exception:
        return None


# ---- Choosing the right place ------------------------------------------
#
# A wrong pin sends the customer to the wrong door, so a candidate is used
# only when its name, emirate and country agree with the offer and no other
# equally good candidate is somewhere else. Otherwise: no coordinates.

_EMIRATES = ("abu dhabi", "dubai", "sharjah", "ajman", "fujairah",
             "ras al khaimah", "umm al quwain")
_UAE_BOX = (22.5, 26.5, 51.0, 56.5)           # lat min/max, lon min/max
_SAME_SPOT_KM = 0.3
_NAME_FILLER = frozenset(
    "the a an and by at of al el restaurant cafe hotel resort spa llc "
    "uae dubai abu dhabi".split())
_BUSINESS_WORDS = frozenset(
    "medical center centre clinic hospital salon beauty gym fitness club "
    "lounge bar shop store trading general company services service car "
    "rental group international kitchen grill".split())
# Words of an address that say nothing about which place it is.
_ADDRESS_FILLER = frozenset(
    "shop unit floor ground first second level building gate no near "
    "opposite next to".split())
_PLACE_FILLER = frozenset(
    "uae united arab emirates emirate abu dhabi dubai sharjah ajman fujairah "
    "ras al khaimah umm quwain city cities mall centre center street road "
    "all across multiple selected participating branches branch outlets "
    "outlet stores store locations location online worldwide in and the at "
    "of".split())


_REGION_WORDS = frozenset(
    "uae united arab emirates emirate abu dhabi dubai sharjah ajman fujairah "
    "ras al khaimah umm quwain ksa gcc online worldwide nationwide all across "
    "and".split())


def is_venue(location: str) -> bool:
    """True when a location names more than a country, emirate or "online"."""
    return bool(set(_words(location)) - _REGION_WORDS)


def _words(text: str) -> list:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['’]", "", text)
    return re.findall(r"[^\W_]+", text)


def _same_word(a: str, b: str) -> bool:
    """Equal, or a transliteration or spelling variant (Terraza/Terrazza)."""
    return a == b or (min(len(a), len(b)) >= 5
                      and SequenceMatcher(None, a, b).ratio() >= 0.85)


def _has_run(name: list, title: list) -> bool:
    """The name appears in the title on word boundaries, spaces aside
    ("Derma Dent" in "Dermadent Clinic", but not "Spa" in "Workspace")."""
    wanted = "".join(name)
    for i in range(len(title)):
        run = ""
        for word in title[i:]:
            run += word
            if run == wanted:
                return True
    return False


def _title_has_name(name: str, title: str) -> bool:
    m, t = _words(name), _words(title)
    if not m or not t:
        return False
    if _has_run(m, t):
        return True
    core = [w for w in m if w not in _NAME_FILLER] or m
    return sum(any(_same_word(w, x) for x in t) for w in core) / len(core) >= 0.6


def _missing_words(name: str, title: str, around: str) -> set:
    """Words that tell this merchant apart and that neither the candidate's
    title nor the offer's area explains ("Dent" for "Derma One")."""
    t = _words(title)
    known = set(_words(around))
    squashed = "".join(t)
    return {w for w in _words(name)
            if w not in _NAME_FILLER | _BUSINESS_WORDS and len(w) > 1
            and w not in known and w not in squashed
            and not any(_same_word(w, x) for x in t)}


def _name_matches(merchant: str, title: str, around: str = "") -> bool:
    """`around` is the offer location plus the candidate address: it has to
    confirm the venue of a "Restaurant, Hotel" style merchant before the
    restaurant name alone is trusted."""
    if _title_has_name(merchant, title) and not _missing_words(merchant, title, around):
        return True
    parts = re.split(r",|-\s| – | \| | at ", merchant, maxsplit=1)
    if len(parts) < 2:
        return False
    # The hotel or mall that contains the outlet is where the customer goes.
    if (is_venue(parts[1]) and _title_has_name(parts[1], title)
            and not _missing_words(parts[1], title, around)):
        return True
    if not _title_has_name(parts[0], title) or _missing_words(parts[0], title, around):
        return False
    venue = set(_words(parts[1])) - _PLACE_FILLER - _NAME_FILLER
    return bool(venue & set(_words(f"{title} {around}")))


def _emirates_in(text: str) -> set:
    joined = f" {' '.join(_words(text))} "
    found = {e for e in _EMIRATES if f" {e} " in joined}
    if " al ain " in joined:
        found.add("abu dhabi")
    return found


def _km(a: dict, b: dict) -> float:
    dlat = (a["latitude"] - b["latitude"]) * 111.0
    dlon = (a["longitude"] - b["longitude"]) * 101.0   # at UAE latitudes
    return (dlat * dlat + dlon * dlon) ** 0.5


def _specific_words(merchant: str, location: str) -> set:
    """The words in a location that narrow it below emirate level."""
    words = set(_words(location)) - _PLACE_FILLER - _ADDRESS_FILLER
    return {w for w in words - set(_words(merchant)) if not w.isdigit()}


def _venue_phrases(location: str) -> list:
    """Named venues made of common words only ("Dubai Mall")."""
    return ["".join(_words(part)) for part in str(location or "").split(",")
            if len(_words(part)) > 1 and is_venue(part)
            and {w for w in _words(part) if not w.isdigit()} - _ADDRESS_FILLER]


def _name_is_venue(merchant: str, location: str) -> bool:
    """The location only repeats the merchant ("Ain Dubai" at "Ain Dubai")."""
    rest = set(_words(location)) - set(_words(merchant)) - _REGION_WORDS
    return not rest


def possible_places(location: str, places: list) -> list:
    """Candidates the offer's emirate and country do not rule out."""
    stated = _emirates_in(location)
    abroad = set(_words(location)) - _PLACE_FILLER
    kept = []
    for p in places or []:
        lat, lon = p.get("latitude"), p.get("longitude")
        if lat is None or lon is None or (lat == 0 and lon == 0):
            continue
        found = _emirates_in(p.get("address") or "")
        if stated and found and not stated & found:
            continue
        inside = (_UAE_BOX[0] <= lat <= _UAE_BOX[1]
                  and _UAE_BOX[2] <= lon <= _UAE_BOX[3])
        where = f"{p.get('title') or ''} {p.get('address') or ''}"
        if not inside and not abroad & set(_words(where)):
            continue
        kept.append(p)
    return kept


def pick_place(merchant: str, location: str, is_chain: bool,
               places: list) -> tuple:
    """(place, "ok") when one candidate clearly is the offer's outlet,
    else (None, reason)."""
    specific = _specific_words(merchant, location)
    matches = []
    area = set(_words(location)) | _REGION_WORDS
    for p in possible_places(location, places):
        if not _name_matches(merchant, p.get("title") or "",
                             f"{location} {p.get('address') or ''}"):
            continue
        title = _words(p.get("title") or "")
        # A result named only after the offer's area is the area itself.
        if set(title) <= area and not _has_run(_words(merchant), title):
            continue
        matches.append(p)
    if not matches:
        return None, "no candidate matches name and area"

    phrases = _venue_phrases(location)

    def overlap(p):
        where = _words(f"{p.get('title') or ''} {p.get('address') or ''}")
        squashed = "".join(where)
        whole = any(phrase in squashed for phrase in phrases)
        return len(specific & set(where)) + (10 if whole else 0)

    best = max(overlap(p) for p in matches)
    # The offer names a place: a candidate that shows no sign of it is
    # another branch, even when it is the only one returned.
    named_only_by_region = not specific and not (phrases and is_venue(location))
    if best:
        matches = [p for p in matches if overlap(p) == best]
    elif not named_only_by_region and not _name_is_venue(merchant, location):
        return None, "stated place not confirmed"
    elif is_chain:
        return None, "chain with no branch named"
    if any(_km(matches[0], p) > _SAME_SPOT_KM for p in matches[1:]):
        return None, "several possible branches"
    return matches[0], "ok"


# ---- Second check for doubtful places ------------------------------------

_DOUBTFUL = ("stated place not confirmed", "no candidate matches name and area")
_VERIFY_BATCH = 20
_VERIFY_SYSTEM = (
    "For each numbered card offer you get the merchant, the offer text, the "
    "stated location and lettered map search results. Pick the result that is "
    "clearly the SAME venue or branch, allowing for spelling, translation, or "
    "the hotel or mall that contains the outlet. A different branch, a "
    "different business with a similar name, or an area instead of the venue "
    "is not a match. If unsure answer null: the customer travels there. "
    'Return ONLY JSON: {"results": [{"i": 1, "choice": "A"}, '
    '{"i": 2, "choice": null}]}')
_LETTERS = "ABCDE"


async def _verify_places(doubts: list, verify_fn, log_fn) -> int:
    """`doubts` is [(record, candidates)]. Pins only what the model picks from
    the candidates offered; any failure leaves the record unpinned. Returns
    the number of records pinned."""
    # One question per distinct merchant and location, shared by its offers.
    unique: dict = {}
    for rec, places in doubts:
        key = (str(rec.get("merchant")).lower(), str(rec.get("location")).lower())
        unique.setdefault(key, (places, []))[1].append(rec)
    asked = list(unique.values())

    async def check(batch):
        blocks = []
        for n, (places, same) in enumerate(batch, 1):
            rec = same[0]
            offer = f"{rec.get('title')}. {rec.get('description')}"[:400]
            lines = [f"{n}. merchant: {rec.get('merchant')}",
                     f"   offer: {offer}",
                     f"   location: {rec.get('location')}"]
            lines += [f"   {letter}) {p.get('title')} | {p.get('address')}"
                      for letter, p in zip(_LETTERS, places)]
            blocks.append("\n".join(lines))
        try:
            reply = await asyncio.to_thread(verify_fn, _VERIFY_SYSTEM,
                                            "\n\n".join(blocks))
            for item in reply.get("results") or []:
                n = item.get("i")
                choice = str(item.get("choice") or "").upper()
                if not (isinstance(n, int) and 0 < n <= len(batch) and len(choice) == 1):
                    continue
                places, same = batch[n - 1]
                index = _LETTERS.find(choice)
                if 0 <= index < len(places):
                    for rec in same:
                        rec["benefit_latitude"] = float(places[index]["latitude"])
                        rec["benefit_longitude"] = float(places[index]["longitude"])
        except Exception as e:
            log_fn(f"  ⚠ place check failed, {len(batch)} left unpinned: {e}")

    await asyncio.gather(*(check(asked[i:i + _VERIFY_BATCH])
                           for i in range(0, len(asked), _VERIFY_BATCH)))
    return sum(1 for rec, _ in doubts if rec.get("benefit_latitude"))


def _needs_geo(rec: dict) -> bool:
    location = str(rec.get("location") or "").lower()
    online = r"\bonline\b|\be-?commerce\b|\bwebsite\b|\bapp only\b"
    if re.search(online, location):
        rest = re.sub(online + r"|\b(only|store|shop|book|available|at|via|and)\b",
                      " ", location)
        if not is_venue(rest):
            return False
    if rec.get("benefit_type") == "insurance":
        return False
    if ";" in location:          # several places left in one record
        return False
    return (float(rec.get("benefit_latitude")  or 0) == 0
            and float(rec.get("benefit_longitude") or 0) == 0
            and bool((rec.get("merchant") or "").strip()))


async def enrich_records(records: list[dict],
                         *,
                         api_key: Optional[str],
                         log_fn: Any = print,
                         max_concurrency: int = 8,
                         verify_fn: Any = None) -> list[dict]:
    """
    Backfill benefit_latitude/longitude on each
    hydrated record in-place. Returns the same list (for chaining).

    api_key=None or "" → no-op (logs a skip line and returns unchanged).

    Concurrency: at most `max_concurrency` Serper requests in flight at
    once.

    Cache layout:
      places_cache: (merchant_lc, location_lc) -> Places candidates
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
    skipped: dict[str, int] = {}
    doubts: list = []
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
            if kind == "geo" and isinstance(res, list):
                merchant_location = rec.get("location") or ""
                place, reason = pick_place(merchant, merchant_location,
                                           bool(rec.get("_is_chain")), res)
                if not place:
                    skipped[reason] = skipped.get(reason, 0) + 1
                    unnamed_chain = (rec.get("_is_chain")
                                     and not _specific_words(merchant, merchant_location))
                    near = possible_places(merchant_location, res)[:len(_LETTERS)]
                    if reason in _DOUBTFUL and near and not unnamed_chain:
                        doubts.append((rec, near))
                    continue
                rec["benefit_latitude"]  = float(place["latitude"])
                rec["benefit_longitude"] = float(place["longitude"])
                # "UAE" or "Dubai" says nothing about where to go.
                if place.get("address") and not is_venue(merchant_location):
                    rec["location"] = place["address"]
            elif kind == "geo":
                skipped["lookup failed"] = skipped.get("lookup failed", 0) + 1

    await asyncio.gather(*(enrich_one(r) for r in records),
                         return_exceptions=False)

    if doubts and verify_fn:
        pinned = await _verify_places(doubts, verify_fn, log_fn)
        log_fn(f"  🌍 second check: {pinned} of {len(doubts)} doubtful offers pinned")

    geo_filled = sum(1 for r in records
                     if float(r.get("benefit_latitude") or 0) != 0)
    log_fn(f"  🌍 Serper done — "
           f"geo: {geo_filled}/{len(records)} "
           f"(API: {api_calls['places']}, cache hit: {cache_hits['places']}) · "
           f"self-ref skipped: {self_ref_skipped[0]}")
    if skipped:
        log_fn("  🌍 no pin: " + ", ".join(f"{k}: {v}" for k, v in skipped.items()))
    return records
