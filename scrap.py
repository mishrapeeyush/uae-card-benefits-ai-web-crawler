"""
LLM-Guided Universal Scraper — v6
=================================

v6 fixes (over v5):

  1. Card-attribution rewrite
     - In v5, the extractor prompt told the LLM to tag cards itself, which
       caused it to drop records when the page didn't explicitly name a
       card. The user's real case — ENBD bon-appetit / copthorne page,
       seeded with "Skywards Infinite", page mentions no card — produced
       zero records.
     - v6 splits it in two: the LLM extracts deal content only, and leaves
       card_name='' when the page doesn't explicitly name a card. Python
       then FANS OUT — every record with empty card_name gets replicated
       once per card in the input universe. Default mode: all_input.
     - New field on every record: card_name.
     - New CLI flag: --fanout-mode {all_input, crawl_set}.

  2. Pagination engine hardened
     - Numbered-pager JS selector broadened from [class*='pagin'] to
       [class*='pag'] so sites using short class names like 'pag' or 'pgn'
       now match. Also falls back to any container with 3+ sequential
       numeric-text children.
     - expand_initial() returns a load_more_clicked flag. When true, the
       last-ditch '?page=2' URL guess is skipped — without this, infinite-
       scroll sites would be re-navigated to a regressed copy of page 1.

v5 fixes (kept from previous iteration):
  - API listeners properly detached with page.remove_listener in finally.
  - Pagination split into _paginate_by_url and _paginate_by_click, each
    with its own fingerprint set and settle loop.
  - settle_after_pagination polls DOM hash instead of relying on
    networkidle (unreliable on sites with long-poll / heartbeat).
  - structural_fingerprint hashes only deal-container text, ignoring
    large static nav/footer that would otherwise dominate the hash and
    make pagination look like it was looping.
  - Global visited/url_to_cards maps so shared pages aren't crawled once
    per card.

Install:
    pip install playwright beautifulsoup4 openai
    playwright install chromium
    export XAI_API_KEY=xai-...

Run — single URL:
    python scrap.py --url "https://www.emiratesnbd.com/en/deals/bon-appetit" \\
        --card-name "Skywards Infinite" --query "credit card deals"

Run — multi-card single pass (one crawl, fan-out across all cards):
    python scraper_v6.py --cards cards.json --query "credit card deals"

    cards.json =
      [
        {"url": "https://www.emiratesnbd.com/en/deals/bon-appetit", "card_name": "Skywards Infinite"},
        {"url": "https://www.emiratesnbd.com/en/deals/bon-appetit", "card_name": "Platinum Rewards"},
        {"url": "https://www.hdfcbank.com/.../regalia",             "card_name": "HDFC Regalia"}
      ]
"""

import argparse
import asyncio
import calendar
import contextvars
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import weakref
from datetime import datetime, timezone
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

load_dotenv()


# -------- Per-job context (so the API can run jobs in parallel) ----------
# Each /scrape call sets these ContextVars to its own temp dir / log file /
# stats dict. The CLI leaves them unset and we fall back to module-level
# defaults so single-shot scrap.py runs keep their existing behavior.
_output_dir_var = contextvars.ContextVar("scrape_output_dir", default=None)
_log_fp_var     = contextvars.ContextVar("scrape_log_fp", default=None)
_llm_stats_var  = contextvars.ContextVar("scrape_llm_stats", default=None)

# Process-wide semaphore that bounds total in-flight LLM extraction calls
# across every concurrent /scrape job AND every snapshot-level fan-out
# within a job. Lazily initialized inside the running event loop because
# asyncio.Semaphore must be created with a loop available.
_extract_sem: "asyncio.Semaphore | None" = None


def _get_extract_sem():
    global _extract_sem
    if _extract_sem is None:
        _extract_sem = asyncio.Semaphore(CONFIG.get("llm_extract_concurrency", 8))
    return _extract_sem


# Process-wide cap on extra tabs opened by filter sweeps, across all pages
# and jobs (each tab is a full page in Chromium).
_chip_tab_sem: "asyncio.Semaphore | None" = None


def _get_chip_tab_sem():
    global _chip_tab_sem
    if _chip_tab_sem is None:
        _chip_tab_sem = asyncio.Semaphore(CONFIG["filter_tabs_total"])
    return _chip_tab_sem


_owned_tabs = weakref.WeakSet()   # pages we opened on purpose


async def _new_tab(ctx):
    pg = await ctx.new_page()
    _owned_tabs.add(pg)
    return pg


def _guard_context(ctx):
    """Close every page in `ctx` that we did not open ourselves: windows a
    click opens (target=_blank, window.open) pile up (146 seen on one bank
    page after its "+" clicks) and slow every later navigation. Catches
    popups even after their opener tab has closed."""
    async def close_stray(pg):
        await asyncio.sleep(0.3)     # let _new_tab register an own page first
        if pg in _owned_tabs:
            return
        for _ in range(4):           # a page still being created can refuse the first close
            try:
                await pg.close()
                return
            except Exception:
                await asyncio.sleep(0.5)
    ctx.on("page", lambda pg: asyncio.ensure_future(close_stray(pg)))


def get_output_dir():
    d = _output_dir_var.get()
    return Path(d) if d else Path(".")


def out_path(config_key):
    """Resolve a CONFIG file-path key to an absolute path under the active
    output dir. Falls back to cwd in CLI mode."""
    return get_output_dir() / CONFIG[config_key]


def get_llm_stats():
    """Return the active stats dict (per-job in API mode, module-level
    fallback otherwise)."""
    s = _llm_stats_var.get()
    if s is not None:
        return s
    return _llm_stats_default

try:
    from openai import OpenAI
except ImportError:
    print("ERROR: pip install openai")
    sys.exit(1)

# ========================= CONFIG =========================

CONFIG = {
    "parallel_tabs":        12,
    "max_pages":            1500,
    "scroll_rounds":        8,
    "page_timeout":         25000,
    "idle_timeout":         5000,
    "delay_ms":             400,
    "headless":             True,
    "same_domain":          True,
    "max_accordion_clicks": 25,

    "max_pagination_pages":        1000,
    "pagination_delay_ms":         200,
    "pagination_content_timeout":  6000,   # settle_after_pagination budget
    "pagination_settle_interval":  400,    # poll period for hash-stable check
    "pagination_stable_polls":     2,      # N consecutive identical hashes = stable

    "enable_filter_enum":          True,   # iterate filter chips/tabs per page
    "max_filter_chips":            60,     # hard cap on chips clicked per page
    "filter_stop_after":           3,      # end a filter group after this many clicks in a row that add nothing
    "filter_parallel_tabs":        3,      # filter chips per page run in this many fresh tabs at once
    "filter_tabs_total":           6,      # ...and at most this many such tabs process-wide
    "render_timeout":              12000,  # _wait_rendered: max wait for loaders to clear and text to settle
    "page_expand_budget_s":        240,    # per page: filter/checkbox sweeps stop starting new clicks after this
    "max_numbered_sweep":          1000,   # iteration cap for elided-pager walk

    # Load-more loop: keep clicking '+' / Load-More until body text stops
    # growing. Mashreq offers grid needs ~15+ clicks to reveal all cards.
    "max_load_more_iterations":    40,
    "load_more_wait_ms":           900,
    "load_more_growth_tolerance":  100,    # body.innerText delta to count as "grew"

    "snapshot_text_cap":           500000,  # stored per snapshot; sent to the LLM in chunks
    "extract_chunk_chars":         50000,   # one extractor call per chunk of this size
    "extract_max_chunks":          10,      # beyond this the tail is dropped and logged

    "router_model":         "grok-4-1-fast-reasoning",
    "router_batch_size":    25,
    "extractor_model":      "grok-4-1-fast-reasoning",   # was grok-4.20-reasoning;
                                                          # 3-5× faster, same quality
                                                          # for structured extraction.
    "llm_extract_concurrency": 8,   # max in-flight extractor calls across
                                    # all parallel_tabs workers — keeps
                                    # xAI rate limits from biting under
                                    # snapshot fan-out.
    "max_url_list":         5000,
    "extractor_max_tokens": 32000,

    "leaf_file":    "urls_leaf.json",
    "branch_file":  "urls_branch.json",
    "cards_map_file": "urls_cards_map.json",   # {url: [card_name, ...]}
    "output_file":  "output.json",
    "log_file":     "run.log",

    "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/122.0.0.0 Safari/537.36"),

    "xai_base_url": "https://api.x.ai/v1",
}

SKIP = re.compile(
    r"\.(pdf|zip|jpg|jpeg|png|gif|webp|svg|mp4|mp3|exe|doc|xls)(\?|$)|"
    r"mailto:|tel:|javascript:|^#|/login|/signup|/register|/logout|"
    r"/search\?|/share\?",
    re.I,
)

# ========================= SCHEMA =========================

_DATE_FMTS = (
    # ISO and ISO-ish, in priority order
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d",
    "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
    "%m-%d-%Y", "%m/%d/%Y", "%m.%d.%Y",
    "%d-%m-%y", "%d/%m/%y",
    "%d %b %Y", "%d %B %Y",        # 31 Dec 2026 / 31 December 2026
    "%b %d %Y", "%B %d %Y",        # Dec 31 2026
    "%b %d, %Y", "%B %d, %Y",      # Dec 31, 2026
    "%d-%b-%Y", "%d-%B-%Y",
    "%d-%b-%y", "%d %b %y", "%d %B %y", "%d.%m.%y", "%m/%d/%y",
)
_MONTH_FMTS = ("%B %Y", "%b %Y", "%Y-%m", "%m/%Y")
_DATE_PREFIX = re.compile(
    r"^(?:(?:offer |promotion )?(?:valid|expires?|expiry|ends?)\b|until\b|till\b|"
    r"up ?to\b|end of\b|by\b|on\b|from\b|starting\b|and\b|including\b|the\b|:|-)\s*")


def _parse_date_to_ms(s, end=False):
    """
    Parse an LLM-emitted date string into unix epoch milliseconds (UTC).
    `end` dates cover the whole day (and the whole month or year when the
    page only says that much). Returns 0 for empty/unparseable input.
    Numbers are taken as ms or seconds, except YYYYMMDD.
    """
    if s is None or s == "":
        return 0
    if isinstance(s, (int, float)):
        n = int(s)
        if 19000101 <= n <= 21001231:
            s = f"{n // 10000}-{n // 100 % 100:02d}-{n % 100:02d}"
        else:
            if n <= 0:
                return 0
            return n if n > 10_000_000_000 else n * 1000
    s = str(s).strip().lower()
    s = re.sub(r"\([^)]*\)|\b(?:mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|"
               r"satur|sun)(?:day)?\b\.?|\binclusive\b|\bat \d{1,2}:\d{2}.*$|,",
               " ", s)
    if re.fullmatch(r"\s*(?:19|20)\d{6}\s*", s):
        s = f"{s.strip()[:4]}-{s.strip()[4:6]}-{s.strip()[6:]}"
    s = " ".join(s.split())
    s = re.sub(r"(?<=\d)t\d{2}:\d{2}.*$| \d{1,2}:\d{2}.*$", "", s)
    year_only = re.fullmatch(r".*end of (\d{4})", s)
    s = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\bsept\b", "sep", s)
    s = re.sub(r"\b([a-z]{3,9})\.", r"\1", s)
    s = s.strip(" .")
    while True:
        cut = _DATE_PREFIX.sub("", s)
        if cut == s:
            break
        s = cut
    s = " ".join(re.sub(r"\bof\b", " ", s).split())

    day = None
    if year_only:
        y = int(year_only.group(1))
        day = datetime(y, 12, 31) if end else datetime(y, 1, 1)
    for fmt in _DATE_FMTS:
        if day:
            break
        try:
            day = datetime.strptime(s, fmt)
        except ValueError:
            pass
    for fmt in _MONTH_FMTS:
        if day:
            break
        try:
            day = datetime.strptime(s, fmt)
            if end:
                day = day.replace(day=calendar.monthrange(day.year, day.month)[1])
        except ValueError:
            pass
    if not day:
        span = re.split(r"\s+(?:-|–|—|to)\s+", s)
        if len(span) == 2 and all(_parse_date_to_ms(x) for x in span):
            return _parse_date_to_ms(span[1 if end else 0], end)
        return 0
    if not 2000 <= day.year <= 2100:
        return 0
    if end:
        day = day.replace(hour=23, minute=59, second=59)
    return int(day.replace(tzinfo=timezone.utc).timestamp() * 1000)


CATEGORIES = ("flights", "hotels", "food", "fuel", "fashion", "others")
# Only unambiguous synonyms: "shopping", "travel" or "lifestyle" are not.
_CATEGORY_SYNONYMS = {
    "flight": "flights", "airline": "flights", "airlines": "flights",
    "hotel": "hotels", "dining": "food", "restaurant": "food",
    "restaurants": "food", "grocery": "food", "groceries": "food",
    "petrol": "fuel", "jewellery": "fashion", "jewelry": "fashion",
    "apparel": "fashion",
}


def _normalize_category(value):
    v = str(value or "").strip().lower()
    v = _CATEGORY_SYNONYMS.get(v, v)
    return v if v in CATEGORIES else "others"


EMPTY_RECORD = {
    "card_name":         "",   # NEW in v5
    "title":             "",
    "merchant_name":     "",
    "benefit_type":      "",
    "category":          "",
    "value":             "",
    "location":          "",
    "description":       "",
    "terms":             "",
    "source_url":        "",
    "benefit_url":       "",
    "image_url":         "",
    "needs_geocoding":   False,
    "is_chain":          False,
    "benefit_latitude":  0,
    "benefit_longitude": 0,
    # Unix epoch milliseconds. The LLM emits a date string here
    # ("2026-12-31"); _clean_and_fanout() normalizes that same field to
    # an int (ms) before storage, so downstream code only sees an int64.
    "valid_from":        0,
    "valid_until":       0,
}

SCHEMA_DESC = """
Fields:
- card_name:      name of the credit card this benefit applies to (e.g.
                  "HDFC Regalia"). If the page is unambiguously for one
                  card (page title or breadcrumb names it), use that. If
                  the page lists benefits for multiple cards, pick the
                  card whose visual section contains this benefit. Leave
                  "" if truly unknown.
- title:          max 8 words, user-facing headline
- merchant_name:  the business, government department, school or other
                  payee where the benefit is used. ALWAYS REQUIRED —
                  never leave empty. An offer page usually names it in a
                  heading or on its own line above the offer (e.g. "Home
                  Style", then "0% Easy Payment Plans ..." → "Home Style");
                  "Dine at Carluccio's" → "Carluccio's". The bank or program
                  that runs the website is NOT the merchant just because it
                  runs the site or finances the plan: use its name only when
                  no other business is named and the benefit is its own
                  (e.g. "Refer a friend", "Welcome bonus"). Never return "".
- benefit_type:   ONE of: discount | cashback | points | miles | lounge_access |
                          complimentary | insurance | fee_waiver | installment | other
- category:       ONE of: flights | hotels | food | fuel | fashion | others.
                  Judge by what the MERCHANT SELLS, not by how the benefit
                  is paid out (cashback, points, instalments) and not by a
                  nearby section label on the page: a hotel is "hotels" and
                  an optician "fashion" even on an instalment list.
                    flights: air tickets, airline miles, airport lounges,
                             flight insurance and baggage
                    hotels:  stays, room discounts, hotel-booking sites
                    food:    restaurants (also inside a hotel), cafes, food
                             delivery, supermarkets
                    fuel:    petrol stations (not roadside assistance)
                    fashion: clothing, footwear, bags, luggage, jewellery,
                             watches, eyewear
                    others:  everything else: beauty, perfume, spa (also
                             inside a hotel), salon, electronics, home,
                             software, cinema, attractions, car rental,
                             general cashback or points, banking products
                  Use "others" unless one of the five clearly fits.
- value:          short punchy line like "25% off" or "0% for 12 months"
- location:       where the customer has to GO, in the page's own words:
                  venue or branch, mall or building, street or area, city
                  (e.g. "Zuma, Gate Village 6, DIFC, Dubai"). Give the most
                  specific place stated; never shorten it to a city or
                  country when the page says more. When the page names
                  several venues for one offer (in a list, the title, the
                  description or the terms and conditions), give every one, separated by "; ". Separate
                  cities or emirates with ", " instead. "Online" if online only. "" if the
                  page does not say. Never guess a branch or area.
- description:    1-2 specific user-facing sentences.
                  BAD:  "Get discount at hotels."
                  GOOD: "Get 25% off at Jumeirah Hotels when booking direct with Visa."
- terms:          user-facing T&C (min spend, validity, exclusions). "" if none on page.
- source_url:     URL of page extracted from
- benefit_url:    direct redeem link OR same as source_url
- image_url:      hero/deal image URL (skip logos)
- needs_geocoding: true if specific outlet address, false if online/chain-wide
- is_chain:       true if merchant has many locations
- benefit_latitude/longitude: copy them only from the map links or
                  coordinates given for THIS offer's venue, else 0
- valid_from:   ISO date string for offer start IF stated on the page
                (e.g. "2026-01-01"). Numeric dates on these pages are
                day/month/year: "05/06/2026" is 5 June. Return "" if the
                page does not state a start date.
                Python will convert this string to a unix epoch ms int.
- valid_until:  ISO date string for offer end. Same rules. "valid till
                31 Dec 2026" → "2026-12-31". Month only ("till June
                2026") → "June 2026". Return "" for open-ended / perpetual /
                "no end date" offers. NEVER guess if the page doesn't
                state an end date — leave it "".
"""

# ========================= xAI CLIENT =========================

_xai_client = None
_llm_stats_default = {"router_calls": 0, "extractor_calls": 0,
                      "in_tokens": 0, "out_tokens": 0}
# Back-compat alias — older code reads _llm_stats directly.
_llm_stats = _llm_stats_default


def xai():
    global _xai_client
    if _xai_client is None:
        api_key = os.environ.get("XAI_API_KEY")
        if not api_key:
            raise RuntimeError("Set XAI_API_KEY environment variable")
        _xai_client = OpenAI(api_key=api_key, base_url=CONFIG["xai_base_url"])
    return _xai_client


def llm_call(model, system, user, max_tokens=2000):
    resp = xai().chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
    )
    stats = get_llm_stats()
    if resp.usage:
        stats["in_tokens"]  += resp.usage.prompt_tokens or 0
        stats["out_tokens"] += resp.usage.completion_tokens or 0
    return resp.choices[0].message.content or ""


def parse_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    for i, c in enumerate(text):
        if c in "{[":
            text = text[i:]
            break
    last = max(text.rfind("]"), text.rfind("}"))
    if last > 0:
        text = text[:last + 1]
    return json.loads(text)


# ========================= LLM: URL ROUTER =========================

ROUTER_SYSTEM = """You are a navigation classifier for a web crawler focused on
card benefits, deals, offers, and merchant discounts.

Classify each given URL into exactly ONE of these 4 categories:

  "LEAF"   — A page about ONE specific deal/merchant/benefit.
  "BRANCH" — A pure listing/category page with links to more deals.
  "BOTH"   — A listing that also shows inline deal content on the same page.
             When unsure between BRANCH and BOTH, prefer BOTH.
  "IGNORE" — Irrelevant (login, privacy, careers, help, blog, press, about).

Return ONLY a JSON object mapping each input URL string to its classification.
"""


async def llm_classify_urls(query, url_items, log_fn, card_filter=""):
    result = {}
    bs = CONFIG["router_batch_size"]
    for i in range(0, len(url_items), bs):
        batch = url_items[i:i + bs]
        card_line = (
            f"Target card: \"{card_filter}\". Classify IGNORE any URL or link text that is "
            f"clearly about a DIFFERENT specific card product (another card's own page or "
            f"offers). Keep general offer listings, merchant/offer detail pages, and pages "
            f"for the target card.\n\n" if card_filter else "")
        prompt = (
            f"User is looking for: {query}\n\n{card_line}"
            f"Classify each URL:\n"
            f"{json.dumps(batch, ensure_ascii=False, indent=2)}\n\n"
            f"Return a JSON object mapping url -> LEAF|BRANCH|BOTH|IGNORE."
        )
        try:
            resp = await asyncio.to_thread(
                llm_call, CONFIG["router_model"], ROUTER_SYSTEM, prompt, 3000
            )
            get_llm_stats()["router_calls"] += 1
            data = parse_json(resp)
            if isinstance(data, dict):
                for u, v in data.items():
                    v = str(v).upper().strip()
                    if v in ("LEAF", "BRANCH", "BOTH", "IGNORE"):
                        result[u] = v
            log_fn(f"  router batch {i // bs + 1}: classified {len(data)}/{len(batch)}")
        except Exception as e:
            log_fn(f"  ⚠ router error batch {i // bs + 1}: {e} (fallback: BOTH)")
            for it in batch:
                result.setdefault(it["url"], "BOTH")

    for it in url_items:
        result.setdefault(it["url"], "BOTH")

    counts = {"LEAF": 0, "BRANCH": 0, "BOTH": 0, "IGNORE": 0}
    for v in result.values():
        counts[v] = counts.get(v, 0) + 1
    log_fn(f"  classification: {counts}")
    return result


# ========================= LLM: EXTRACTOR =========================

EXTRACTOR_SYSTEM = f"""You extract structured benefit/deal data from a web page.

{SCHEMA_DESC}

CRITICAL RULES:
- First count every offer card or list entry on the page. Return a JSON object:
  {{"offer_count": <that number>, "records": [ {{...}}, {{...}}, ... ]}}
- Extract EVERY distinct deal/benefit/offer visible on the page, top to bottom,
  including repeated merchants and featured sections. Do not summarise, sample
  or stop early. An empty list is only right when the page shows no offer.
- If the page has NO deal content, return {{"records": []}}.
- Only use information actually on the page. Never invent or hallucinate.
- Leave fields as "" or 0 if not found.
- For benefit_type and category, pick the single best-fit enum.
- Keep each title under 8 words.
- Each description must be SPECIFIC — what, where, how much. Not generic.
- Return ONLY the JSON object. No prose, no code fences.
"""


def _build_card_context_block(page_card_hints, all_input_cards):
    """
    Render a user-message block that tells the LLM how to tag cards.

    v6 semantics:
      - page_card_hints  = set of cards whose BFS path reached THIS url.
                           Used as a soft hint to the LLM.
      - all_input_cards  = the full list of cards the user seeded with.
                           This is the universe for post-hoc fan-out — the
                           LLM doesn't need to know it.

    The prompt tells the LLM:
      (1) Extract every deal whether or not a card is named.
      (2) If the page explicitly names a specific card for a deal,
          put that card in card_name.
      (3) Otherwise leave card_name="" — Python will fan out to all
          applicable cards. DO NOT guess.
    """
    if page_card_hints:
        hint_line = (
            f"While crawling, this page was reached via these cards: "
            f"{sorted(page_card_hints)}. Use that only as a hint; the "
            f"'explicit card' rule below still governs card_name."
        )
    else:
        hint_line = ""

    return f"""Card-name rule (important):
  • If the page content visibly and unambiguously names ONE credit card
    for a given deal (e.g. 'Exclusive for HDFC Regalia', or a card-logo
    badge next to the offer), set card_name to that card's name.
  • OTHERWISE leave card_name = "" (empty string). DO NOT guess.
    The system will fan the deal out to all applicable cards in
    post-processing. Leaving it empty is the CORRECT behavior when the
    page does not explicitly tie the deal to one specific card.
{hint_line}"""


_CARD_FILLER = {"credit", "card", "cards", "the", "by", "and", "&"}


_CARD_ANY = {"all", "any"}


def _card_tokens(name):
    return {t for t in re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
            if t not in _CARD_FILLER}


def _card_matches_filter(card_name, card_filter):
    """Match on word sets, ignoring 'credit card' filler and word order:
    one name's words must all appear in the other's. Tolerates
    filter='Solitaire' vs 'Mashreq Solitaire Credit Card' and 'Visa
    Infinite' vs 'Infinite Visa'; 'Emirates NBD Platinum' does not match
    'Emirates NBD Visa Infinite'."""
    if not card_filter:
        return True
    words, b = _card_tokens(card_name), _card_tokens(card_filter)
    a = words - _CARD_ANY
    if not a and words & _CARD_ANY:      # "All credit cards" covers the requested one
        return True
    return bool(a) and bool(b) and (a <= b or b <= a)


_OFFER_SIGNS = re.compile(
    r"\d\s*%|\bAED\s*\d|\bdiscount|\bcashback|\bcomplimentary\b|\bfree\b|"
    r"buy (?:1|one)", re.I)


def _reply_records(reply):
    """(records, number of offers the model says the page has)."""
    data = parse_json(reply)
    records = data.get("records", []) if isinstance(data, dict) else []
    if not isinstance(records, list):
        records = []
    try:
        claimed = int(data.get("offer_count") or 0)
    except (AttributeError, TypeError, ValueError):
        claimed = 0
    return records, claimed


def _add_missed(first, second):
    """`first` plus what only the second answer has. Two answers word titles
    differently, so offers are matched on merchant, numbers and place."""
    def key(r):
        if not isinstance(r, dict):
            return None
        return (_norm_key(r.get("merchant_name")),
                tuple(sorted(_numbers(r.get("value")))),
                _norm_key(r.get("location")))
    seen = Counter(key(r) for r in first)
    extra = []
    for r in second:
        if seen[key(r)]:
            seen[key(r)] -= 1
        else:
            extra.append(r)
    return list(first) + extra


def _extract_once(url, snapshot, query,
                  page_card_hints, all_input_cards, fanout_mode,
                  log_fn, card_filter="",
                  program_name="", tier=""):
    """
    One extractor call over snapshot["text"]. Returns None when the call or
    its JSON failed (so the caller can retry on smaller text), else records.

    Hybrid extraction: DOM text + intercepted API data + card context.

    v6: card_name is handled in two phases.
      Phase 1 — LLM:     only sets card_name when the page explicitly
                         names the card. Otherwise leaves it "".
      Phase 2 — Python:  records with empty card_name are FANNED OUT to
                         multiple records, one per card in the fan-out
                         universe (either all input cards or just the
                         crawl-set for this URL, depending on fanout_mode).

    Why this split? Bank sites rarely name a card on the deal page — the
    deal usually applies to every eligible card. Asking the LLM to guess
    leads to missing records. Empty-then-fanout gives the user the full
    cross-product they actually want.
    """
    api_data = snapshot.get("api_data", [])
    card_block = _build_card_context_block(page_card_hints, all_input_cards)

    filter_block = ""
    if card_filter:
        filter_block = f"""

STRICT CARD FILTER — return ONLY deals for: "{card_filter}"
  • Include a deal if the page text, badge, section heading, or surrounding
    visual context ties it to "{card_filter}" (exact name or a clearly
    abbreviated/qualified form of it, e.g. 'Solitaire' ⇄ 'Mashreq Solitaire').
  • Include a deal that needs no particular card: open to ALL of this issuer's
    cards, to all customers, to everyone or the public, or listed with no card
    condition, even under its own section or heading, or open to a whole card
    network (Visa, Mastercard) unless the page shows "{card_filter}" is on
    another one. "{card_filter}" holders get it too — set card_name = "{card_filter}".
  • SKIP a deal only when the page limits it to cards or customers that do not
    include "{card_filter}".
  • If unsure, prefer to INCLUDE rather than drop. Python will re-filter.
"""

    loyalty_block = ""
    if tier or program_name:
        prog_part = f' (program: "{program_name}")' if program_name else ""
        # Loyalty programs have a much broader concept of "benefit" than
        # a typical credit-card offer page. Spell it out so the LLM doesn't
        # silently skip experience / redemption / member-perk pages.
        broad_def = """
WHAT COUNTS AS A "BENEFIT" FOR THIS LOYALTY PROGRAM (broad definition):
The LLM should treat ALL of the following as extractable benefits, not
just discounts. If the page describes any of these in a way a member
could realistically use, EXTRACT it as a record:
  • Discounts, cashback, points multipliers, fee waivers (standard offers).
  • EXPERIENCES — spa visits, restaurant dining, hotel stays, lounge
    access, golf rounds, theme-park entry, concert/event access — listed
    as redeemable or accessible to members of this program. The page
    describing the experience IS the benefit; extract one record per
    experience.
  • POINTS REDEMPTIONS — items, services, or experiences that can be
    redeemed for the program's points (e.g. "1,500 points for a spa
    treatment", "5,000 points for a hotel night").
  • TIER PERKS — lounge access, room upgrades, late checkout, priority
    boarding, personal shopper, concierge, free WiFi, complimentary
    breakfast, birthday/anniversary rewards, welcome bonuses.
  • EARN ACCELERATORS — "5x points at restaurants", "double points on
    weekends", category multipliers.
For an experience or redemption page, set:
  - title       = the experience/redemption name
  - merchant    = the venue/partner (hotel, spa, restaurant) hosting it
  - value       = the points cost OR "Complimentary" OR the discount %
  - description = what the member gets, in 1-2 specific sentences
  - benefit_type = 'complimentary' for free/included perks, 'points' for
                   redemption pages, 'discount' for percentage-off
"""

        if tier:
            loyalty_block = f"""

LOYALTY PROGRAM CONTEXT{prog_part}:
This card is a member of the "{tier}" tier{f' in the "{program_name}" program' if program_name else ''}.
{broad_def}
STRICT TIER FILTER — return ONLY benefits that a "{tier}"-tier holder receives:
  • INCLUDE if explicitly named for "{tier}" tier (exact or abbreviated).
  • INCLUDE if universal / un-tiered (no tier gating on the page) — these
    apply to every member of {f'"{program_name}"' if program_name else 'the program'}.
  • INCLUDE if explicitly named for a LOWER tier than "{tier}".
    Tier hierarchies are inclusive — a "{tier}" member also receives every
    benefit listed for tiers BELOW them.
    Common orderings (lowest → highest):
      Classic / Standard / Silver / Blue   <  Gold   <  Platinum   <  Signature / World / Infinite
      Tier 1 < Tier 2 < Tier 3 ...
      Basic < Preferred < Premium < Exclusive
    If the tier names on this page don't match the common orderings, use
    your judgment based on the order they're listed on the page (left→right
    or top→bottom is almost always lowest → highest).
  • SKIP if the benefit is explicitly restricted to a HIGHER tier than
    "{tier}" (e.g. asking for Silver, skip benefits labeled "Gold only" /
    "Platinum members" / "Top tier").
  • If you cannot tell which tier a benefit belongs to, INCLUDE it
    (universal treatment) — Python will not re-drop these.
"""
        else:
            # program_name only — no filtering, just disambiguation context
            loyalty_block = f"""

LOYALTY PROGRAM CONTEXT:
This card is part of the "{program_name}" loyalty program.
{broad_def}
No tier filtering — return every benefit available to the program.
"""

    prompt = f"""User's goal: {query}{filter_block}{loyalty_block}

URL: {url}

{card_block}

Page title: {snapshot.get('title', '')}

Main text (from DOM):
{snapshot.get('text', '')}

Headings:
{json.dumps(snapshot.get('headings', [])[:30], ensure_ascii=False)}

Candidate images:
{json.dumps(snapshot.get('images', [])[:20], ensure_ascii=False)}

Candidate CTA links:
{json.dumps(snapshot.get('cta_links', [])[:20], ensure_ascii=False)}

Map links and coordinates found on the page:
{json.dumps(snapshot.get('map_links', []), ensure_ascii=False)}

Intercepted API responses (backend JSON — use these when DOM text is sparse):
{json.dumps(api_data[:5], ensure_ascii=False)[:6000]}

Extract EVERY distinct benefit/deal you can see, regardless of whether a
specific card is named. Leave card_name="" when the page does not
explicitly name a card — that's the correct behavior.

Return ONLY the JSON object with "records".
"""

    def _fanout_universe_for(record):
        """
        Pick which cards a record should be fanned out to when the LLM
        left card_name empty.
        """
        # When the user pinned a single card via --card-filter, only that
        # card may be emitted — no fan-out to other cards in the input set.
        if card_filter:
            return [card_filter]
        if fanout_mode == "crawl_set" and page_card_hints:
            return sorted(page_card_hints)
        if all_input_cards:
            return sorted(all_input_cards)
        if page_card_hints:
            return sorted(page_card_hints)
        return [""]

    def _clean_and_fanout(records, source_url, seen):
        cleaned = []
        dropped_by_filter = 0
        for r in records:
            if not isinstance(r, dict):
                continue
            if not (r.get("title") or r.get("merchant_name")):
                continue

            explicit_card = (r.get("card_name") or "").strip()

            if explicit_card:
                # LLM specified a card. Drop it if it doesn't match the filter.
                if card_filter and not _card_matches_filter(explicit_card, card_filter):
                    dropped_by_filter += 1
                    continue
                target_cards = [explicit_card]
            else:
                # Fan out (filter-aware via _fanout_universe_for).
                target_cards = _fanout_universe_for(r)

            for tc in target_cards:
                rec = dict(EMPTY_RECORD)
                rec.update({k: v for k, v in r.items() if k in EMPTY_RECORD})
                rec["card_name"] = tc
                rec["source_url"] = source_url
                rec["benefit_url"] = rec.get("benefit_url") or source_url
                # Normalize date strings the LLM put into valid_from /
                # valid_until → unix epoch ms (int64). LLMs are good at
                # extracting ISO strings, bad at computing epochs — so we
                # do the math in Python. Bad / unparseable → 0.
                rec["valid_from"]  = _parse_date_to_ms(rec.get("valid_from"))
                rec["valid_until"] = _parse_date_to_ms(rec.get("valid_until"), end=True)
                if rec["valid_until"] and rec["valid_from"] > rec["valid_until"]:
                    log_fn(f"  ⚠ start date after end date, both dropped: "
                           f"{rec.get('title')}")
                    rec["valid_from"] = rec["valid_until"] = 0
                rec["category"] = _normalize_category(rec.get("category"))
                if not _coords_in_source(rec, seen):
                    rec["benefit_latitude"] = rec["benefit_longitude"] = 0
                cleaned.extend(_split_venues(rec))
        if card_filter and dropped_by_filter:
            log_fn(f"  ✂ dropped {dropped_by_filter} record(s) not matching '{card_filter}'")
        return cleaned

    try:
        resp = llm_call(
            CONFIG["extractor_model"],
            EXTRACTOR_SYSTEM,
            prompt,
            CONFIG["extractor_max_tokens"],
        )
        get_llm_stats()["extractor_calls"] += 1
        records, claimed = _reply_records(resp)
        # The model sometimes answers with part of a page, or nothing at all.
        if len(records) < claimed or (not records and _OFFER_SIGNS.search(
                snapshot.get("text", ""))):
            log_fn(f"  🔁 {len(records)} of {claimed} offers listed, asking again")
            try:
                again = llm_call(CONFIG["extractor_model"], EXTRACTOR_SYSTEM,
                                 prompt, CONFIG["extractor_max_tokens"])
                get_llm_stats()["extractor_calls"] += 1
                records = _add_missed(records, _reply_records(again)[0])
            except Exception as e:
                log_fn(f"  ⚠ retry failed, keeping the first answer: {e}")
        cleaned = _clean_and_fanout(records, url, prompt)

        if not cleaned and api_data:
            log_fn("  🔁 DOM extraction empty — retrying with API-only prompt")
            api_prompt = f"""User's goal: {query}{filter_block}{loyalty_block}

URL: {url}

{card_block}

Extract deals ONLY from this intercepted API data (ignore DOM text):

{json.dumps(api_data)[:12000]}

Return JSON: {{"records": [ ... ]}}
"""
            resp2 = llm_call(
                CONFIG["extractor_model"],
                EXTRACTOR_SYSTEM,
                api_prompt,
                CONFIG["extractor_max_tokens"],
            )
            get_llm_stats()["extractor_calls"] += 1
            data2 = parse_json(resp2)
            records2 = data2.get("records", []) if isinstance(data2, dict) else []
            cleaned = _clean_and_fanout(records2, url, api_prompt)

        # Log a fan-out summary so the user can audit it
        log_fn(f"  ✓ extracted {len(cleaned)} records from {url[:80]}"
               + (" [+API]" if api_data else "")
               + (f" (fan-out across {len(all_input_cards)} cards)"
                  if all_input_cards and len(all_input_cards) > 1 else ""))
        return cleaned

    except Exception as e:
        log_fn(f"  ⚠ extraction failed for {url[:80]}: {e}")
        return None


def _split_text(text, size, overlap=500):
    """Cut text into <= size pieces on whitespace; consecutive pieces overlap
    so an offer straddling a cut appears whole in one of them."""
    if len(text) <= size:
        return [text]
    parts, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            cut = text.rfind(" ", start + size // 2, end)
            end = cut if cut > 0 else end
        parts.append(text[start:end])
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return parts


def extract_with_llm(url, snapshot, query,
                     page_card_hints, all_input_cards, fanout_mode,
                     log_fn, card_filter="",
                     program_name="", tier=""):
    """Extract records from a snapshot of any size: the text is sent in
    chunks, and a chunk whose call or JSON fails is halved and retried, so
    a long page no longer silently yields nothing. Duplicates produced by
    chunk overlap are removed later by record_hash."""
    chunks = _split_text(snapshot.get("text", ""), CONFIG["extract_chunk_chars"])
    if len(chunks) > CONFIG["extract_max_chunks"]:
        log_fn(f"  ⚠ {url[:80]}: {len(chunks)} chunks, only the first "
               f"{CONFIG['extract_max_chunks']} are extracted")
        chunks = chunks[:CONFIG["extract_max_chunks"]]

    def run(text, api_data, depth):
        snap = {**snapshot, "text": text, "api_data": api_data}
        got = _extract_once(url, snap, query, page_card_hints, all_input_cards,
                            fanout_mode, log_fn, card_filter, program_name, tier)
        if got is not None:
            return got
        if depth >= 2 or len(text) < 4000:
            log_fn(f"  ⚠ {url[:80]}: chunk of {len(text)} chars lost after retries")
            return []
        half = len(text) // 2
        cut = text.rfind(" ", 0, half + 500)
        cut = cut if cut > 0 else half
        log_fn(f"  🔁 retrying {len(text)}-char chunk as two halves")
        return (run(text[:cut + 500], [], depth + 1)
                + run(text[max(cut - 500, 0):], [], depth + 1))

    out = []
    for i, ch in enumerate(chunks):
        out.extend(run(ch, snapshot.get("api_data", []) if i == 0 else [], 0))
    return out


# ========================= HELPERS =========================

def norm_url(url):
    try:
        p = urlparse(url)
        return urlunparse((p.scheme, p.netloc,
                           p.path.rstrip("/") or "/", "", p.query, ""))
    except Exception:
        return url


def clean_text(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


_SECOND_LEVEL = {"com", "co", "net", "org", "gov", "edu", "ac"}


def site_root(host_or_url):
    """Registrable-style root: 'www.emiratesnbd.com' and
    'lifestyle.emiratesnbd.com' both give 'emiratesnbd.com'; 'x.com.ae'
    keeps three labels. Banks serve offers from sibling subdomains."""
    h = (host_or_url or "").lower()
    if "//" in h:
        h = urlparse(h).netloc
    h = h.split("@")[-1].split(":")[0].strip(".")
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def same_domain(url, base):
    try:
        return site_root(url) == site_root(base)
    except Exception:
        return False


def _split_venues(rec):
    """One record per named venue, so each gets its own pin. Emirates and
    "online" are never split, and a chain with no venue named is left alone."""
    from serper import is_venue
    parts = [p.strip() for p in str(rec.get("location") or "").split(";")
             if p.strip()]
    venues = [p for p in parts if is_venue(p)]
    if len(parts) < 2 or not venues:
        return [rec]
    rest = ", ".join(p for p in parts if p not in venues)
    # Page coordinates belong to at most one of them.
    return [{**rec, "location": place, "benefit_latitude": 0,
             "benefit_longitude": 0}
            for place in venues + ([rest] if rest else [])]


def _coords_in_source(rec, source):
    """True only when both coordinates literally appear in what the model was
    given, so an invented position never reaches the output."""
    try:
        lat = float(rec.get("benefit_latitude") or 0)
        lon = float(rec.get("benefit_longitude") or 0)
    except (TypeError, ValueError):
        return False
    # A round number such as 24.0 would match unrelated page text.
    if not all(len(str(v).partition(".")[2]) >= 3 for v in (lat, lon)):
        return False
    a, b = re.escape(str(lat)[:6]), re.escape(str(lon)[:6])
    if not re.search(f"{a}[\\s\\S]{{0,80}}?{b}|{b}[\\s\\S]{{0,80}}?{a}", source):
        return False
    if 51 <= lat <= 56.5 and 22.5 <= lon <= 26.5:     # swapped for the UAE
        rec["benefit_latitude"], rec["benefit_longitude"] = lon, lat
    return True


def _norm_key(value):
    text = re.sub(r"[^\w%.]+", " ", str(value or "").lower())
    words = [w.strip(".") for w in text.split() if w.strip(".")]
    if words[-1:] == ["uae"] and len(words) > 1:
        words.pop()
    return " ".join(words)


def _numbers(*texts):
    joined = " ".join(str(t or "") for t in texts).replace(",", "")
    return set(re.findall(r"\d+(?:\.\d+)?", joined))


_WRITTEN_DATE = re.compile(
    r"\b(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|"
    r"nov|dec)[a-z]*\.?\s+(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?\d{4}\b|"
    r"\b\d{1,4}[/-]\d{1,2}[/-]\d{2,4}\b", re.I)


def _detail_numbers(rec):
    details = f"{rec.get('description') or ''} {rec.get('terms') or ''}"
    return _numbers(_WRITTEN_DATE.sub(" ", details))


# ---- Second duplicate pass: the same offer worded differently ------------

_DEDUP_SYSTEM = (
    "You are given numbered card offers from ONE merchant at ONE place with the "
    "same discount and dates. Group the ones that are the SAME offer worded "
    "differently. Offers for different products, services, outlets, card "
    "types, days or conditions are different. When unsure, do not group. "
    'Return ONLY JSON: {"groups": [[1, 3]]} or {"groups": []}.')


def _dedup_key(rec):
    """Records may only be compared when all of this agrees."""
    merchant = rec.get("merchant") or rec.get("merchant_name")
    return (rec.get("card_id") or _norm_key(rec.get("card_name")),
            _norm_key(merchant), _norm_key(rec.get("location")),
            tuple(sorted(_numbers(rec.get("value"), rec.get("title")))),
            str(rec.get("benefit_type") or ""),
            rec.get("valid_from") or 0, rec.get("valid_until") or 0)


_TIERS = re.compile(r"\b(classic|silver|gold|platinum|titanium|signature|infinite|"
                    r"world elite|solitaire|ultima)\b", re.I)


def _conditions_agree(a, b):
    """One wording may leave numbers or tiers out, but must not state
    different ones."""
    for x, y in ((_detail_numbers(a), _detail_numbers(b)),
                 tuple({t.lower() for t in _TIERS.findall(str(r.get("title") or ""))}
                       for r in (a, b))):
        if not (x <= y or y <= x):
            return False
    return True


def _merge_into(keep, other):
    for field, value in other.items():
        if value and not keep.get(field):
            keep[field] = value
    for field in ("description", "terms"):
        if len(str(other.get(field) or "")) > len(str(keep.get(field) or "")):
            keep[field] = other[field]


async def merge_reworded_duplicates(records, log_fn):
    """Ask the model about records that agree on every hard fact. Any failure
    or doubt keeps them all."""
    groups = defaultdict(list)
    for rec in records:
        groups[_dedup_key(rec)].append(rec)
    dropped = set()

    async def judge(group):
        offers = [{"n": i + 1, **{k: r.get(k) for k in ("title", "description", "terms")}}
                  for i, r in enumerate(group)]
        try:
            resp = await asyncio.to_thread(
                llm_call, CONFIG["router_model"], _DEDUP_SYSTEM,
                json.dumps(offers, ensure_ascii=False), 2000)
            same_sets = parse_json(resp).get("groups") or []
            for numbers in same_sets:
                chosen = [group[n - 1] for n in dict.fromkeys(numbers)
                          if isinstance(n, int) and 0 < n <= len(group)]
                chosen = [r for r in chosen if id(r) not in dropped]
                if len(chosen) < 2:
                    continue
                keep = max(chosen, key=lambda r: len(str(r.get("description") or ""))
                           + len(str(r.get("terms") or "")))
                for other in chosen:
                    if other is not keep and _conditions_agree(keep, other):
                        _merge_into(keep, other)
                        dropped.add(id(other))
        except Exception as e:
            log_fn(f"  ⚠ duplicate check failed, kept all {len(group)}: {e}")

    await asyncio.gather(*(judge(g[i:i + 30]) for g in groups.values()
                           for i in range(0, len(g), 30) if len(g[i:i + 30]) > 1))
    if dropped:
        log_fn(f"  🧹 merged {len(dropped)} reworded duplicate(s)")
    return [r for r in records if id(r) not in dropped]


def record_hash(rec):
    # The numbers keep apart offers that differ only in their conditions
    # (90 vs 365 days) without depending on the model's wording.
    # Dates and the headline's own numbers are already in the key or vary
    # with wording.
    numbers = sorted(_detail_numbers(rec) - _numbers(rec.get("title"), rec.get("value")))
    key = "|".join([_norm_key(rec.get(k)) for k in
                    ("card_name", "merchant_name", "title", "value",
                     "location", "benefit_type")]
                   + [str(rec.get("valid_from") or ""),
                      str(rec.get("valid_until") or ""),
                      " ".join(numbers)])
    return hashlib.md5(key.encode("utf-8")).hexdigest()


# --- FIX #7: structural fingerprint immune to large static nav/footer ---
_STRUCTURAL_SELECTORS = ["main", "article",
                         "[class*='deal']", "[class*='offer']",
                         "[class*='card']", "[class*='tile']",
                         "[class*='result']", "[class*='item']",
                         "li", "tr"]


def structural_fingerprint(html: str) -> str:
    """
    Hash only the text of repeated result-like containers rather than the
    whole body. This stops identical header/nav/footer text from dominating
    the hash and making pagination appear to loop on page 2.
    """
    try:
        soup = BeautifulSoup(html, "html.parser")
        for bad in soup(["script", "style", "noscript", "nav", "header", "footer"]):
            bad.decompose()
        chunks = []
        seen_node_ids = set()
        for sel in _STRUCTURAL_SELECTORS:
            for el in soup.select(sel):
                # Dedup by memory id so nested matches don't double-count
                if id(el) in seen_node_ids:
                    continue
                seen_node_ids.add(id(el))
                t = el.get_text(separator=" ", strip=True)
                if 10 <= len(t) <= 800:
                    chunks.append(t)
        if not chunks:
            chunks = [soup.get_text(separator=" ", strip=True)[:8000]]
        blob = "\n".join(chunks)
        return hashlib.md5(blob.encode("utf-8", errors="replace")).hexdigest()
    except Exception:
        return hashlib.md5(html[:4000].encode("utf-8", errors="replace")).hexdigest()


# ========================= LOGGING =========================

# Module-level fallback; per-job log fp lives in _log_fp_var.
_log_fp = None


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    fp = _log_fp_var.get() or _log_fp
    if fp:
        try:
            fp.write(line + "\n")
            fp.flush()
        except Exception:
            pass


# ========================= API INTERCEPTION =========================

_API_KEYWORDS = {
    "deal", "offer", "promo", "promotion", "benefit", "merchant",
    "privilege", "reward", "campaign", "cashback", "discount",
    "card", "category", "voucher", "coupon", "partner", "listing", "dining",
}


def attach_api_listeners(page, api_bucket, log_fn=log):
    """
    Returns the listener function so the caller can page.remove_listener()
    it in a finally block. This fixes the v4 leak where listeners piled up
    across URLs in the same tab.
    """
    seen_api_urls = set()

    async def _handle(response):
        try:
            if len(api_bucket) >= 20:
                return
            ct = response.headers.get("content-type", "")
            if "application/json" not in ct and "text/json" not in ct:
                return
            url_lower = response.url.lower()
            if url_lower in seen_api_urls:
                return
            if not any(kw in url_lower for kw in _API_KEYWORDS):
                return
            try:
                data = await response.json()
            except Exception:
                return
            seen_api_urls.add(url_lower)
            api_bucket.append({"url": response.url, "data": data})
            log_fn(f"  📡 API captured: {response.url[:80]}")
        except Exception:
            pass

    def wrapper(r):
        asyncio.ensure_future(_handle(r))

    page.on("response", wrapper)
    return wrapper


# ========================= EXPAND / ACCORDION =========================

ACCORDION_SELECTORS = [
    "[aria-expanded='false']",
    "button:has-text('View Details')",
    "button:has-text('Details')",
    "button:has-text('Read more')",
    "button:has-text('Read More')",
    "button:has-text('Show more')",
    "button:has-text('Show More')",
    "button:has-text('View all')",
    "button:has-text('See more')",
    "button:has-text('Terms')",
    "a:has-text('View Details')",
    "a:has-text('Read more')",
    "[class*='accordion']:not([class*='expanded']):not([class*='open'])",
    "[class*='read-more']",
    "[class*='show-more']",
    ".terms-trigger",
    "summary",
]

LOAD_MORE_SELECTORS = [
    "button:has-text('Load More')",
    "button:has-text('Load more')",
    "button:has-text('Show More')",
    "button:has-text('More')",
    "[class*='load-more']",
    "[class*='loadmore']",
    "a:has-text('Load More')",
    "a:has-text('Load more')",
    # aria-label fallbacks for icon-only buttons
    "button[aria-label*='load more' i]:not([disabled])",
    "button[aria-label*='show more' i]:not([disabled])",
    "button[aria-label*='view more' i]:not([disabled])",
    "button[aria-label*='more offer' i]:not([disabled])",
    "button[aria-label*='more deal' i]:not([disabled])",
    "a[aria-label*='load more' i]",
    "a[aria-label*='show more' i]",
    "a[aria-label*='view more' i]",
    # class-name fallbacks for plus/expand patterns
    "[class*='plus-btn']:not([disabled])",
    "[class*='plus-button']:not([disabled])",
    "[class*='add-more']:not([disabled])",
    "[class*='expand-btn']:not([disabled])",
]


# JS detector for icon-only "+" buttons (no readable text label).
# Targets Mashreq-style circular orange "+" loaders at the bottom of an
# offer grid. Clicks at most a few visible candidates per pass; the outer
# loop in expand_initial calls this multiple times so a "+" revealed by
# previous clicks gets clicked too.
PLUS_BUTTON_JS = r"""
(() => {
  // Three discovery paths feed a single candidate pool, each candidate is
  // walked up to its nearest clickable ancestor (handles Mashreq-style
  // <div cursor:pointer><svg>plus</svg></div> markup that's not a <button>).
  //   A) any visible leaf whose entire visible text is "+" / "＋"
  //   B) any visible SVG that *looks* like a plus icon (class hint OR
  //      structural: a centered cross of two perpendicular lines/paths)
  //   C) any element with aria-label/title saying "load|show|view more"
  //      OR a word-bounded "load-more"-style class
  // Negative filters then weed out close-X, off-site links, header/nav/
  // footer/dialog ancestors, and known CTA labels (login, apply, signin…).

  const NEG_HINTS = ['close','cancel','reset','remove','delete','minus',
    'dismiss','clear','search','login','signin','sign in','signup','sign up',
    'register','apply','submit','enroll','subscribe','contact','locate',
    'language','arabic','english','product','plan','tariff','calculator',
    'compare','share','copy','download','print','help','support','faq',
    'about','privacy','terms','cookie','consent','accept','reject'];
  const DISALLOWED_TAGS = new Set(['HEADER','NAV','FOOTER','ASIDE','DIALOG']);
  const DISALLOWED_ROLES = new Set(['dialog','menu','menubar','navigation',
    'banner','contentinfo','alertdialog','tooltip']);
  const DISALLOWED_CLS_RE = /(^|[-_\s])(navbar|nav-?bar|main-?nav|top-?nav|side-?nav|navigation|header-?nav|footer|breadcrumb|stick(y)?-?(nav|header)|modal|drawer|popup|tooltip)([-_\s]|$)/;
  const POS_CLASS_RE = /(^|[-_\s])(load-?more|loadmore|show-?more|view-?more|see-?more|add-?more|more-?btn|more-?button|plus-?btn|plus-?button|expand-?btn|expand-?button|see-?all|view-?all)([-_\s]|$)/;
  const POS_PHRASE_RE = /(load|show|view|see)\s+(more|all)\b|\bmore\s+(offers?|deals?|results?|items?|merchants?|partners?)\b/;

  const sameOrigin = (href) => {
    if (!href) return true;
    if (href.startsWith('#') || href.startsWith('javascript:')) return true;
    try {
      const u = new URL(href, location.href);
      return (u.origin === location.origin && u.pathname === location.pathname);
    } catch (e) { return false; }
  };

  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10) return false;
    const cs = window.getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') return false;
    if (parseFloat(cs.opacity || '1') < 0.1) return false;
    return true;
  };

  // Tags that are typically *inside* a click target (icons / inline content)
  // — never treat as the clickable host even if they inherit cursor:pointer.
  const TIGHT_INNER_TAGS = new Set(['SVG','I','SPAN','IMG','USE','PATH',
    'CIRCLE','LINE','RECT','POLYGON','POLYLINE','G','TEXT','EM','STRONG','B']);

  // SVG elements' .className is an SVGAnimatedString, not a plain string.
  const getClassStr = (el) => {
    if (!el) return '';
    const c = el.className;
    if (typeof c === 'string') return c;
    if (c && typeof c.baseVal === 'string') return c.baseVal;
    if (el.getAttribute) return el.getAttribute('class') || '';
    return '';
  };

  const isClickable = (el) => {
    if (!el || !el.tagName) return false;
    const tag = el.tagName.toUpperCase();
    if (TIGHT_INNER_TAGS.has(tag)) return false;  // walk past icon wrappers
    if (tag === 'BUTTON' || tag === 'A') return true;
    const role = el.getAttribute && el.getAttribute('role');
    if (role === 'button' || role === 'link') return true;
    if (el.onclick != null) return true;
    if (el.getAttribute && el.getAttribute('onclick')) return true;
    if (el.hasAttribute && (el.hasAttribute('data-action') ||
        el.hasAttribute('data-click') || el.hasAttribute('@click'))) return true;
    try {
      const cs = window.getComputedStyle(el);
      if (cs.cursor === 'pointer') return true;
    } catch (e) {}
    return false;
  };

  const findClickableHost = (el) => {
    let n = el;
    for (let i = 0; i < 8 && n && n.nodeType === 1; i++) {
      if (isClickable(n)) return n;
      n = n.parentElement;
    }
    return null;
  };

  const isInDisallowedArea = (el) => {
    let n = el;
    for (let i = 0; i < 12 && n && n.nodeType === 1; i++) {
      if (DISALLOWED_TAGS.has(n.tagName)) return true;
      const role = n.getAttribute && n.getAttribute('role');
      if (role && DISALLOWED_ROLES.has(role.toLowerCase())) return true;
      const cls = getClassStr(n).toLowerCase();
      const id  = (n.id || '').toLowerCase();
      if (DISALLOWED_CLS_RE.test(cls) || DISALLOWED_CLS_RE.test(id)) return true;
      n = n.parentElement;
    }
    return false;
  };

  const looksNegative = (host) => {
    if (host.disabled) return true;
    if (host.getAttribute && host.getAttribute('aria-disabled') === 'true') return true;
    const txt   = (host.innerText || '').trim().toLowerCase();
    const aria  = (host.getAttribute('aria-label') || '').toLowerCase();
    const title = (host.getAttribute('title') || '').toLowerCase();
    const cls   = getClassStr(host).toLowerCase();
    // A clickable host with substantial text content (>3 chars, not just "+")
    // is treated as a labeled CTA — match against negative hints in its text.
    if (txt.length > 3 && txt !== 'load more' && txt !== 'show more'
        && txt !== 'view more' && txt !== 'see more' && txt !== 'view all'
        && !POS_PHRASE_RE.test(txt)) {
      // not a load-more textual button — only allow via class/aria/icon paths
      // and reject if it matches negative hints
      const blob = txt + ' ' + cls + ' ' + aria + ' ' + title;
      if (NEG_HINTS.some(h => blob.includes(h))) return true;
    } else {
      const blob = cls + ' ' + aria + ' ' + title;
      if (NEG_HINTS.some(h => blob.includes(h))) return true;
    }
    return false;
  };

  const isOffsiteAnchor = (host) => {
    if (host.tagName !== 'A') return false;
    return !sameOrigin(host.getAttribute('href'));
  };

  const looksLikePlusSvg = (svg) => {
    const r = svg.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) return false;
    const ratio = r.width / Math.max(1, r.height);
    if (ratio < 0.55 || ratio > 1.8) return false;
    const cls = getClassStr(svg).toLowerCase();
    if (/(^|[-_\s])(plus|add|expand)([-_\s]|$)/.test(cls)) return true;
    const html = (svg.outerHTML || '').toLowerCase();
    if (html.includes('plus') || html.includes(' icon-plus') ||
        html.includes('iconplus')) return true;

    // Structural: two perpendicular line/rect children forming a cross.
    let hasV = false, hasH = false;
    for (const ln of svg.querySelectorAll('line')) {
      const x1 = parseFloat(ln.getAttribute('x1') || '0');
      const y1 = parseFloat(ln.getAttribute('y1') || '0');
      const x2 = parseFloat(ln.getAttribute('x2') || '0');
      const y2 = parseFloat(ln.getAttribute('y2') || '0');
      if (Math.abs(x2 - x1) < 2 && Math.abs(y2 - y1) > 4) hasV = true;
      if (Math.abs(y2 - y1) < 2 && Math.abs(x2 - x1) > 4) hasH = true;
    }
    if (hasV && hasH) return true;

    // <rect> pair forming a cross
    const rects = svg.querySelectorAll('rect');
    if (rects.length >= 2) {
      let h = false, v = false;
      for (const rc of rects) {
        const w = parseFloat(rc.getAttribute('width') || '0');
        const hh = parseFloat(rc.getAttribute('height') || '0');
        if (w > hh * 2) h = true;
        if (hh > w * 2) v = true;
      }
      if (h && v) return true;
    }

    // Path with two perpendicular strokes:  M..H..  +  M..V..
    const paths = svg.querySelectorAll('path');
    let pH = false, pV = false;
    for (const pa of paths) {
      const d = (pa.getAttribute('d') || '').toLowerCase();
      if (/[mM][^a-z]*[hH][^vV]*$/.test(d) || /h\d+(\s|$)/.test(d)) pH = true;
      if (/[mM][^a-z]*[vV][^hH]*$/.test(d) || /v\d+(\s|$)/.test(d)) pV = true;
    }
    if (pH && pV) return true;
    // Single path containing both H and V commands (common plus encoding)
    for (const pa of paths) {
      const d = (pa.getAttribute('d') || '').toLowerCase();
      if (/h\d/.test(d) && /v\d/.test(d)) return true;
    }
    return false;
  };

  const candidates = new Set();

  // PATH A: textual "+"
  try {
    const tw = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
    let n;
    while ((n = tw.nextNode())) {
      const t = (n.nodeValue || '').trim();
      if (t !== '+' && t !== '＋') continue;
      const parent = n.parentElement;
      if (!parent || !isVisible(parent)) continue;
      const ptxt = (parent.innerText || '').trim();
      if (ptxt !== '+' && ptxt !== '＋') continue;
      const host = findClickableHost(parent);
      if (host) candidates.add(host);
    }
  } catch (e) {}

  // PATH B: plus-shape SVG
  for (const svg of document.querySelectorAll('svg')) {
    try {
      if (!isVisible(svg)) continue;
      if (!looksLikePlusSvg(svg)) continue;
      const host = findClickableHost(svg);
      if (host) candidates.add(host);
    } catch (e) {}
  }

  // PATH C: semantic aria-label / class names
  for (const el of document.querySelectorAll('button, [role="button"], a, [class*="more"], [class*="load"]')) {
    try {
      if (!isVisible(el)) continue;
      const aria = (el.getAttribute('aria-label') || '').toLowerCase();
      const title = (el.getAttribute('title') || '').toLowerCase();
      const cls = getClassStr(el).toLowerCase();
      if (POS_PHRASE_RE.test(aria) || POS_PHRASE_RE.test(title) || POS_CLASS_RE.test(cls)) {
        const host = findClickableHost(el) || el;
        candidates.add(host);
      }
    } catch (e) {}
  }

  // Click filtered candidates
  let clicked = 0;
  const candArr = [...candidates];
  for (const host of candArr) {
    if (clicked >= 3) break;
    try {
      if (!isVisible(host)) continue;
      if (isInDisallowedArea(host)) continue;
      if (isOffsiteAnchor(host)) continue;
      if (looksNegative(host)) continue;
      host.scrollIntoView({block: 'center'});
      host.click();
      clicked++;
    } catch (e) {}
  }
  return clicked;
})()
"""


# Discover groups of checkbox-based filters (Mashreq's Category sidebar:
# Popular Offers / Special promotions / Dining / Hotel / Shopping / etc).
# The chip enumerator deliberately skips containers with <input>, so
# checkbox filters need their own discovery + toggle pass.
CHECKBOX_FILTERS_JS = r"""
(() => {
  const cssPath = (el) => {
    const parts = [];
    let n = el;
    while (n && n.nodeType === 1 && parts.length < 6) {
      let s = n.tagName.toLowerCase();
      if (n.id) { s += '#' + CSS.escape(n.id); parts.unshift(s); break; }
      if (n.parentElement) {
        const sib = Array.from(n.parentElement.children).filter(c => c.tagName === n.tagName);
        if (sib.length > 1) s += ':nth-of-type(' + (sib.indexOf(n) + 1) + ')';
      }
      parts.unshift(s);
      n = n.parentElement;
    }
    return parts.join(' > ');
  };

  const labelFor = (cb) => {
    if (cb.id) {
      const lbl = document.querySelector('label[for="' + CSS.escape(cb.id) + '"]');
      if (lbl) return lbl.innerText.trim();
    }
    const ariaLbl = cb.getAttribute('aria-label');
    if (ariaLbl) return ariaLbl.trim();
    // Closest enclosing label
    const enclosing = cb.closest('label');
    if (enclosing) return (enclosing.innerText || '').trim();
    // Sibling text (label rendered alongside the input)
    let p = cb.parentElement;
    if (p) {
      const t = (p.innerText || '').trim();
      if (t && t.length < 80) return t;
    }
    return '';
  };

  const isChecked = (cb) => {
    if (cb.tagName === 'INPUT') return !!cb.checked;
    const a = cb.getAttribute('aria-checked');
    return a === 'true';
  };

  // Find every visible checkbox
  const allBoxes = Array.from(document.querySelectorAll(
    'input[type="checkbox"], [role="checkbox"]'
  )).filter(cb => {
    // Cookie dialogs and site chrome hold toggles that filter nothing.
    if (cb.closest('header, footer, nav, dialog, [role=dialog], [role=alertdialog], [aria-modal=true], [role=banner], [role=contentinfo]')) return false;
    const r = cb.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) {
      // hidden native checkbox styled via a sibling — still visible if its
      // label is. Accept if it has a usable label.
      return !!labelFor(cb);
    }
    return true;
  });

  if (allBoxes.length < 2) return [];

  // Group by nearest common ancestor that contains 2-15 checkboxes.
  const groups = [];
  const seenParents = new Set();
  for (const cb of allBoxes) {
    let p = cb.parentElement;
    for (let i = 0; i < 8 && p; i++) {
      const kids = p.querySelectorAll('input[type="checkbox"], [role="checkbox"]');
      if (kids.length >= 2 && kids.length <= 15) {
        if (!seenParents.has(p)) {
          seenParents.add(p);
          const labels = [];
          const checked = [];
          for (const k of kids) {
            const lbl = labelFor(k);
            labels.push((lbl || '').slice(0, 50));
            checked.push(isChecked(k));
          }
          // Try to find a group heading nearby for log clarity
          let heading = '';
          let h = p;
          for (let j = 0; j < 4 && h; j++) {
            const hd = h.querySelector(':scope > h1, :scope > h2, :scope > h3, :scope > h4, :scope > [class*="title"], :scope > [class*="heading"]');
            if (hd) { heading = (hd.innerText || '').trim().slice(0, 40); break; }
            h = h.parentElement;
          }
          groups.push({path: cssPath(p), labels, checked_initial: checked, heading});
        }
        break;
      }
      p = p.parentElement;
    }
  }
  return groups;
})()
"""


CHECKBOX_TOGGLE_JS = r"""
((args) => {
  const parent = document.querySelector(args.path);
  if (!parent) return false;
  const kids = parent.querySelectorAll('input[type="checkbox"], [role="checkbox"]');
  const cb = kids[args.idx];
  if (!cb) return false;
  // Prefer clicking the associated label (works around hidden-input styling)
  let target = cb;
  if (cb.id) {
    const lbl = document.querySelector('label[for="' + CSS.escape(cb.id) + '"]');
    if (lbl) target = lbl;
  } else if (cb.closest('label')) {
    target = cb.closest('label');
  }
  try { target.scrollIntoView({block: 'center'}); } catch (e) {}
  target.click();
  return true;
})
"""


async def click_load_more_until_settled(page, log_fn=log):
    """
    Repeatedly click '+' / Load-More buttons until body.innerText.length
    stops growing. Used by expand_initial on first page load AND by the
    filter / checkbox enumerators after each filter change (because SPAs
    like Mashreq keep the same URL when categories are toggled, and the
    "+" button reappears under each filtered view — we have to exhaust it
    again to harvest all per-category offers).

    Returns total number of clicks made.
    """
    max_iter   = CONFIG.get("max_load_more_iterations", 40)
    wait_ms    = CONFIG.get("load_more_wait_ms", 900)
    growth_tol = CONFIG.get("load_more_growth_tolerance", 100)

    try:
        last_len = await page.evaluate("document.body.innerText.length") or 0
    except Exception:
        return 0

    total_clicks = 0
    no_growth = 0
    left_page = set()      # labels of "More" controls that were really links away
    home = urlparse(page.url).path

    for it in range(max_iter):
        clicked = 0
        went_back = False

        # CSS-selector pass.
        for sel in LOAD_MORE_SELECTORS:
            if went_back:
                break
            try:
                btns = await page.query_selector_all(sel)
            except Exception:
                continue
            for btn in btns:
                try:
                    if await btn.is_visible():
                        label = (await btn.inner_text()).strip()
                        if label in left_page:
                            continue
                        await btn.scroll_into_view_if_needed(timeout=500)
                        await btn.click(timeout=1500)
                        await page.wait_for_timeout(300)
                        if urlparse(page.url).path != home:
                            log_fn(f"  ↩ '{label[:30]}' left the page — going back")
                            left_page.add(label)
                            went_back = True
                            await page.go_back(wait_until="domcontentloaded",
                                               timeout=CONFIG["page_timeout"])
                            await _wait_rendered(page)
                            break
                        clicked += 1
                except Exception:
                    pass

        # JS plus-detector pass.
        try:
            url_before = page.url
            n_plus = await page.evaluate(PLUS_BUTTON_JS)
            if isinstance(n_plus, int) and n_plus > 0:
                if page.url != url_before:
                    log_fn(f"  ↩ plus-click navigated away ({page.url[:60]}) — going back")
                    try:
                        await page.go_back(wait_until="domcontentloaded",
                                           timeout=CONFIG["page_timeout"])
                    except Exception:
                        pass
                    break
                clicked += n_plus
        except Exception:
            pass

        if went_back:
            continue
        if clicked == 0:
            break
        total_clicks += clicked

        await page.wait_for_timeout(wait_ms)
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except Exception:
            pass
        await page.wait_for_timeout(300)

        try:
            cur_len = await page.evaluate("document.body.innerText.length") or 0
        except Exception:
            break

        if cur_len <= last_len + growth_tol:
            no_growth += 1
            if no_growth >= 2:
                if total_clicks:
                    log_fn(f"  ➕ load-more loop done after {it + 1} rounds, "
                           f"no growth ({last_len} chars)")
                break
        else:
            no_growth = 0
        last_len = cur_len
    else:
        log_fn(f"  ➕ load-more loop hit max_iter={max_iter} (still growing "
               f"@ {last_len} chars)")

    return total_clicks


async def expand_initial(page, log_fn=log):
    """
    Initial-landing expansion: three phases.
      1. Lazy-scroll: scroll to bottom up to scroll_rounds times so
         infinite-scroll feeds fire.
      2. Load-more loop: repeatedly click '+' / Load-More buttons until
         body.innerText stops growing. Capped by max_load_more_iterations
         and bails when N consecutive clicks produce no growth — so a grid
         with 200 cards behind 20 '+' clicks gets all of them, but we don't
         loop forever on a page where nothing is loading.
      3. Accordions / View-Details toggles.

    Returns True if any Load-More-ish thing was clicked (so the caller
    knows not to also chase URL-pagination on the same page).
    """
    load_more_clicked = False
    plus_total = 0

    # ---- PHASE 1: lazy-scroll ----
    ph, stale = 0, 0
    for _ in range(CONFIG["scroll_rounds"]):
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except Exception:
            break
        await page.wait_for_timeout(500)
        try:
            h = await page.evaluate("document.body.scrollHeight")
        except Exception:
            break
        if h == ph:
            stale += 1
            if stale >= 2:
                break
        else:
            stale = 0
        ph = h

    # ---- PHASE 2: load-more loop driven by text-length growth ----
    n_plus = await click_load_more_until_settled(page, log_fn)
    if n_plus > 0:
        load_more_clicked = True
        plus_total += n_plus

    # ---- PHASE 3: accordions ----
    clicks, cap = 0, CONFIG["max_accordion_clicks"]
    seen_handles = set()
    for sel in ACCORDION_SELECTORS:
        if clicks >= cap:
            break
        try:
            elements = await page.query_selector_all(sel)
        except Exception:
            continue
        for el in elements:
            if clicks >= cap:
                break
            try:
                box = await el.bounding_box()
                key = (round(box["x"]), round(box["y"])) if box else None
                if key and key in seen_handles:
                    continue
                if key:
                    seen_handles.add(key)
                if not await el.is_visible():
                    continue
                await el.scroll_into_view_if_needed(timeout=500)
                await el.click(timeout=1000)
                clicks += 1
                await page.wait_for_timeout(250)
            except Exception:
                continue
    if clicks:
        log_fn(f"  🔽 opened {clicks} accordions/toggles")
    if plus_total:
        log_fn(f"  ➕ clicked {plus_total} '+'/load-more icon button(s)")
    if load_more_clicked:
        log_fn("  ♾️ 'Load More' clicked — treating as infinite-scroll page")
    return load_more_clicked


async def settle_after_pagination(page, prev_fp, log_fn=log):
    """
    After a pagination click / nav, poll the DOM content hash until either:
      - it differs from prev_fp AND has been stable for N consecutive polls, or
      - we exhaust pagination_content_timeout.

    Returns (final_html, final_fp, changed).
    NEVER scrolls or clicks anything — that's expand_initial's job.
    """
    budget_ms    = CONFIG["pagination_content_timeout"]
    poll_ms      = CONFIG["pagination_settle_interval"]
    need_stable  = CONFIG["pagination_stable_polls"]

    last_fp = None
    stable_count = 0
    deadline = asyncio.get_event_loop().time() + budget_ms / 1000.0
    html = ""
    fp = prev_fp

    while asyncio.get_event_loop().time() < deadline:
        try:
            html = await page.content()
        except Exception:
            await page.wait_for_timeout(poll_ms)
            continue
        fp = structural_fingerprint(html)
        if fp == last_fp:
            stable_count += 1
        else:
            stable_count = 0
            last_fp = fp
        if fp != prev_fp and stable_count >= need_stable:
            return html, fp, True
        await page.wait_for_timeout(poll_ms)

    # Timed out. Return whatever we last saw.
    return html, fp, (fp != prev_fp)


# ========================= PAGINATION ENGINE =========================

NEXT_PAGE_SELECTORS = [
    "a[rel='next']",
    "link[rel='next']",
    "a[aria-label*='Next page' i]",
    "button[aria-label*='Next page' i]",
    "a[aria-label='Next' i]",
    "button[aria-label='Next' i]",
    "nav[aria-label*='pag' i] a[aria-label*='Next' i]",
    ".pagination__next:not(.disabled):not([disabled])",
    ".pagination-next:not(.disabled):not([disabled])",
    ".next-page:not(.disabled):not([disabled])",
    "[class*='pagination'] [class*='next']:not([class*='disabled'])",
    "li.next > a",
    "li.next > button",
    "a.next:not(.disabled)",
    "button.next:not([disabled])",
]

# Used only when the above yielded no result. Broader, but restricted to
# elements with small text content so we don't match "Next Steps" buttons.
NEXT_PAGE_TEXT_SELECTORS = [
    "a", "button",
]
NEXT_PAGE_TEXT_MATCHES = {"next", "next ›", "›", "»", "→", "next page", ">"}

PAGE_PARAM_KEYS = ["page", "p", "pg", "pageNo", "pageNum",
                   "page_number", "currentPage"]
# start/offset/from are item offsets, not page numbers: stepping them by 1
# re-fetches overlapping windows until the page cap.

PAGE_PATH_RE = re.compile(r"(.*?/(?:page|p)/?)(\d+)(.*)", re.I)


def _next_url_by_param(url, increment=1):
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)

    for key in PAGE_PARAM_KEYS:
        matched_key = next((k for k in qs if k.lower() == key.lower()), None)
        if matched_key:
            try:
                current = int(qs[matched_key][0])
                nqs = {k: v[:] for k, v in qs.items()}
                nqs[matched_key] = [str(current + increment)]
                return urlunparse(parsed._replace(query=urlencode(nqs, doseq=True)))
            except (ValueError, IndexError):
                pass

    m = PAGE_PATH_RE.match(parsed.path)
    if m:
        new_path = m.group(1) + str(int(m.group(2)) + increment) + m.group(3)
        return urlunparse(parsed._replace(path=new_path))

    return None


def _first_url_with_page_param(url):
    """Append ?page=2 as a last-ditch guess. Only used when truly stuck."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    for key in PAGE_PARAM_KEYS:
        if any(k.lower() == key.lower() for k in qs):
            return None
    nqs = dict(qs)
    nqs["page"] = ["2"]
    return urlunparse(parsed._replace(query=urlencode(nqs, doseq=True)))


async def _find_rel_next(soup, current_url):
    for tag in soup.find_all(["a", "link"], rel=True):
        r = tag.get("rel", [])
        if isinstance(r, list) and "next" in r and tag.get("href"):
            return urljoin(current_url, tag["href"])
    return None


def _looks_disabled(cls: str, aria_disabled: str, disabled: str) -> bool:
    """
    Narrow disabled check — critically does NOT treat 'current' as disabled,
    because Bootstrap-style paginators mark the current page number with
    'current' but that's not our target anyway.
    """
    if disabled is not None:
        return True
    if aria_disabled == "true":
        return True
    cls_l = (cls or "").lower()
    for kw in ("disabled", "is-disabled", "inactive"):
        if kw in cls_l:
            return True
    return False


async def _click_next_page_arrow(page):
    """Strategy: click a dedicated next-arrow element."""
    for sel in NEXT_PAGE_SELECTORS:
        try:
            elements = await page.query_selector_all(sel)
            for el in elements:
                try:
                    if not await el.is_visible():
                        continue
                    cls = await el.get_attribute("class") or ""
                    disabled = await el.get_attribute("disabled")
                    aria_disabled = await el.get_attribute("aria-disabled")
                    if _looks_disabled(cls, aria_disabled, disabled):
                        continue
                    # page numbers and "•••" jumps can carry "next" in a class
                    # (antd: before-jump-next), and clicking one skips pages
                    txt = (await el.inner_text()).strip()
                    if "jump" in cls.lower() or txt.isdigit() or txt in ("...", "…", "•••"):
                        continue
                    await el.scroll_into_view_if_needed(timeout=500)
                    await el.click(timeout=2000)
                    return True
                except Exception:
                    continue
        except Exception:
            continue

    # Fallback: broad text match, but only on short-text elements
    try:
        for sel in NEXT_PAGE_TEXT_SELECTORS:
            elements = await page.query_selector_all(sel)
            for el in elements:
                try:
                    if not await el.is_visible():
                        continue
                    txt = (await el.inner_text()).strip().lower()
                    if txt in NEXT_PAGE_TEXT_MATCHES and len(txt) <= 10:
                        cls = await el.get_attribute("class") or ""
                        disabled = await el.get_attribute("disabled")
                        aria_disabled = await el.get_attribute("aria-disabled")
                        if _looks_disabled(cls, aria_disabled, disabled):
                            continue
                        await el.scroll_into_view_if_needed(timeout=500)
                        await el.click(timeout=2000)
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


async def _click_numbered_page(page):
    """
    Strategy: find the current numbered page marker inside a paginator
    container, then click the next higher numeric sibling. Handles
    '1 2 [3] 4 5' style paginators that have no Next arrow.

    v6: container selector broadened from [class*='pagin'] → [class*='pag']
    so short class names like 'pag' / 'pgn' / 'page-nav' also match, and
    falls back to ANY container whose direct links include sequential
    numeric children when class-based selectors miss.
    """
    js = """
    () => {
      const containerSelectors = [
        "[class*='pag']",
        "[class*='pgn']",
        "nav[aria-label*='pag' i]",
        "ul[class*='page']",
        "ol[class*='page']",
        "[role='navigation']",
      ];
      const seen = new Set();
      const candidates = [];
      for (const s of containerSelectors) {
        for (const c of document.querySelectorAll(s)) {
          if (!seen.has(c)) { seen.add(c); candidates.push(c); }
        }
      }

      // Last-resort: look for any <ul>/<ol>/<div> whose immediate children
      // contain 3+ sequential numeric anchor/button texts.
      if (candidates.length === 0) {
        for (const box of document.querySelectorAll("ul, ol, div, nav")) {
          const nums = Array.from(box.querySelectorAll("a, button"))
            .map(e => parseInt((e.innerText || "").trim(), 10))
            .filter(n => Number.isFinite(n));
          if (nums.length >= 3) {
            const sorted = [...nums].sort((a,b)=>a-b);
            let seq = 0;
            for (let i = 1; i < sorted.length; i++) {
              if (sorted[i] === sorted[i-1] + 1) seq++;
            }
            if (seq >= 2) candidates.push(box);
          }
        }
      }

      for (const container of candidates) {
        const current = container.querySelector(
          ".active, .current, [aria-current='page'], [aria-current='true'], .is-active, .selected"
        );
        if (!current) continue;
        const num = parseInt((current.innerText || "").trim(), 10);
        if (!Number.isFinite(num)) continue;
        const links = container.querySelectorAll("a, button");
        for (const l of links) {
          const t = (l.innerText || "").trim();
          const n = parseInt(t, 10);
          if (n === num + 1) {
            const rect = l.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) {
              l.scrollIntoView({block: 'center'});
              l.click();
              return true;
            }
          }
        }
      }
      return false;
    }
    """
    try:
        return bool(await page.evaluate(js))
    except Exception:
        return False


async def _paginate_by_url(page, start_url, start_html, start_fp, log_fn):
    """
    Try URL-param / path-segment incrementing. Stop on HTTP error, repeat
    content, or max_pagination_pages.
    Returns list of (url, html) including start.
    """
    pages = [(start_url, start_html)]
    seen_fps = {start_fp}
    cur = start_url
    cur_fp = start_fp
    max_p = CONFIG["max_pagination_pages"]

    while len(pages) < max_p:
        candidate = _next_url_by_param(cur)
        if not candidate or norm_url(candidate) == norm_url(cur):
            break
        try:
            resp = await page.goto(candidate, wait_until="domcontentloaded",
                                   timeout=CONFIG["page_timeout"])
            if resp and resp.status >= 400:
                log_fn(f"  ⛔ URL-paging ended at HTTP {resp.status}")
                break
            html, fp, _ = await settle_after_pagination(page, cur_fp, log_fn)
            if fp in seen_fps:
                log_fn("  🔁 URL-paging produced duplicate content — stopping")
                break
            seen_fps.add(fp)
            cur, cur_fp = candidate, fp
            pages.append((cur, html))
            log_fn(f"  📄 (url-pag) page {len(pages)}: {cur[:80]}")
            await page.wait_for_timeout(CONFIG["pagination_delay_ms"])
        except Exception as e:
            log_fn(f"  ⚠ URL-paging nav failed: {e}")
            break
    return pages


async def _click_and_wait(page, click):
    with _Requests(page) as requests:
        if not await click(page):
            return False
        await requests.wait()
    return True


async def _paginate_by_click(page, start_url, start_html, start_fp, log_fn):
    """
    Click-based pagination. We try three click sub-strategies per iteration:
      1) rel=next link in current HTML  (page.goto)
      2) next-arrow click
      3) numbered-page click (current+1)
    Returns list of (url, html) — caller concatenates with URL-paged list.
    """
    pages = [(start_url, start_html)]
    seen_fps = {start_fp}
    cur = start_url
    cur_fp = start_fp
    max_p = CONFIG["max_pagination_pages"]

    while len(pages) < max_p:
        advanced = False

        # Sub-strategy 1: rel=next from the current DOM
        soup = BeautifulSoup(await page.content(), "html.parser")
        nxt = await _find_rel_next(soup, cur)
        if nxt and norm_url(nxt) != norm_url(cur):
            try:
                resp = await page.goto(nxt, wait_until="domcontentloaded",
                                       timeout=CONFIG["page_timeout"])
                if not resp or resp.status < 400:
                    html, fp, changed = await settle_after_pagination(page, cur_fp, log_fn)
                    if changed and fp not in seen_fps:
                        seen_fps.add(fp)
                        cur, cur_fp = nxt, fp
                        pages.append((cur, html))
                        log_fn(f"  📄 (rel=next) page {len(pages)}: {cur[:80]}")
                        advanced = True
            except Exception as e:
                log_fn(f"  ⚠ rel=next nav failed: {e}")

        # Sub-strategy 2: next arrow
        if not advanced:
            if await _click_and_wait(page, _click_next_page_arrow):
                html, fp, changed = await settle_after_pagination(page, cur_fp, log_fn)
                if changed and fp not in seen_fps:
                    seen_fps.add(fp)
                    cur, cur_fp = page.url, fp
                    pages.append((cur, html))
                    log_fn(f"  📄 (next-arrow) page {len(pages)}: {cur[:80]}")
                    advanced = True
                elif not changed:
                    log_fn("  ℹ️ next-arrow produced no content change")

        # Sub-strategy 3: numbered page
        if not advanced:
            if await _click_and_wait(page, _click_numbered_page):
                html, fp, changed = await settle_after_pagination(page, cur_fp, log_fn)
                if changed and fp not in seen_fps:
                    seen_fps.add(fp)
                    cur, cur_fp = page.url, fp
                    pages.append((cur, html))
                    log_fn(f"  📄 (numbered) page {len(pages)}: {cur[:80]}")
                    advanced = True

        if not advanced:
            break
        await page.wait_for_timeout(CONFIG["pagination_delay_ms"])

    return pages


_PAGER_CONTAINER_JS = r"""
(() => {
  const sels = [
    "[class*='pag']","[class*='pgn']",
    "nav[aria-label*='pag' i]","ul[class*='page']","ol[class*='page']",
    "[role='navigation']"
  ];
  const seen = new Set();
  const out = [];
  for (const s of sels)
    for (const c of document.querySelectorAll(s))
      if (!seen.has(c)) { seen.add(c); out.push(c); }
  if (out.length === 0) {
    for (const box of document.querySelectorAll('ul, ol, div, nav')) {
      const nums = Array.from(box.querySelectorAll('a, button'))
        .map(e => parseInt((e.innerText || '').trim(), 10))
        .filter(n => Number.isFinite(n));
      if (nums.length >= 3) {
        const sorted = [...nums].sort((a,b)=>a-b);
        let seq = 0;
        for (let i = 1; i < sorted.length; i++)
          if (sorted[i] === sorted[i-1] + 1) seq++;
        if (seq >= 2) out.push(box);
      }
    }
  }
  return out;
})
"""


async def _sweep_numbered_pages_fp(page, start_fp, seen_fps, log_fn, have=0):
    """
    Fingerprint-driven fallback for SPAs that mark active state via hashed
    utility classes or inline styles instead of .active/.current/[aria-current].

    Walks an *elided* pager (e.g. [1][2][3] … [23]) by re-discovering visible
    numeric chips after every click. Each iteration picks the smallest
    not-yet-visited number visible right now and clicks it. This lets us
    advance through pages 4..22 that only appear after clicking forward.
    `have` is how many pages the caller already captured from this pager.
    """
    list_js = "(() => { const fn = " + _PAGER_CONTAINER_JS + r"""
    ; const containers = fn();
    const nums = new Set();
    for (const c of containers) {
      for (const el of c.querySelectorAll('a, button, [role="button"]')) {
        const t = (el.innerText || '').trim();
        const n = parseInt(t, 10);
        if (!Number.isFinite(n)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        nums.add(n);
      }
    }
    return [...nums].sort((a, b) => a - b);
    })()
    """

    click_js = "((args) => { const fn = " + _PAGER_CONTAINER_JS + r"""
    ; const containers = fn();
    for (const c of containers) {
      const els = Array.from(c.querySelectorAll('a, button, [role="button"]'));
      for (const el of els) {
        const t = (el.innerText || '').trim();
        if (parseInt(t, 10) === args.n) {
          const r = el.getBoundingClientRect();
          if (r.width < 4 || r.height < 4) continue;
          el.scrollIntoView({block: 'center'});
          el.click();
          return true;
        }
      }
    }
    return false;
    })
    """

    out = []
    cap = CONFIG["max_numbered_sweep"]
    cur_fp = start_fp
    visited_nums = set()
    tries = defaultdict(int)     # a slow page can need more than one click
    iterations = 0

    while iterations < cap:
        iterations += 1
        await _wait_loaders(page)    # the pager can vanish while a page loads
        try:
            visible = await page.evaluate(list_js) or []
        except Exception:
            break
        if iterations == 1 and visible and max(visible) <= have:
            break                    # every numbered page is captured already

        next_n = next(
            (n for n in visible
             if isinstance(n, int) and n >= 2
             and n not in visited_nums and tries[n] < 3),
            None,
        )
        if next_n is None:
            break

        tries[next_n] += 1
        with _Requests(page) as requests:
            try:
                clicked = await page.evaluate(click_js, {"n": next_n})
            except Exception:
                clicked = False
            if not clicked:
                continue
            await requests.wait()

        html, fp, changed = await settle_after_pagination(page, cur_fp, log_fn)
        if changed and fp not in seen_fps:
            visited_nums.add(next_n)
            seen_fps.add(fp)
            out.append((page.url, html))
            log_fn(f"  📄 (numbered-fp) page {next_n}: {page.url[:80]}")
            cur_fp = fp
            await page.wait_for_timeout(CONFIG["pagination_delay_ms"])
        elif changed:
            visited_nums.add(next_n)   # a view already captured

    return out


# ========================= FILTER ENUMERATION =========================

def _is_novel(html, seen_lines):
    """True when this view has a text line not seen so far (site chrome
    ignored); its lines are then added to `seen_lines`. A filter view that only
    re-lists offers already captured costs an LLM call and adds nothing."""
    try:
        soup = BeautifulSoup(html, "html.parser")
        for bad in soup(["script", "style", "noscript", "nav", "header", "footer"]):
            bad.decompose()
        text = soup.get_text("\n")
    except Exception:
        return True
    lines = {re.sub(r"\s+", " ", l).strip().lower() for l in text.split("\n")}
    new = {l for l in lines if len(l) >= 20} - seen_lines
    if not new:
        return False
    seen_lines |= new
    return True

#
# Filters (category chips, tabs, dropdowns) often reveal *disjoint* sets of
# offers on SPAs whose URL doesn't change. The enumerator finds chip-like
# groups near the result list, clicks each chip in turn, and runs pagination
# under the resulting filtered state. Same URL, multiple content views.

_DISCOVER_FILTERS_JS = r"""
() => {
  const RESULT_HINTS = ['deal','offer','promo','benefit','merchant',
    'campaign','reward','privilege','listing','tile','card','result'];
  const SKIP_RE = /(login|sign\s*in|sign\s*up|register|share|copy|menu|search|close|cancel|reset|cookie|consent|accept|reject|learn\s*more|language|english|arabic|عربي)/i;

  const cssPath = (el) => {
    const parts = [];
    let n = el;
    while (n && n.nodeType === 1 && parts.length < 6) {
      let s = n.tagName.toLowerCase();
      if (n.id) { s += '#' + CSS.escape(n.id); parts.unshift(s); break; }
      if (n.parentElement) {
        const sib = Array.from(n.parentElement.children).filter(c => c.tagName === n.tagName);
        if (sib.length > 1) s += ':nth-of-type(' + (sib.indexOf(n) + 1) + ')';
      }
      parts.unshift(s);
      n = n.parentElement;
    }
    return parts.join(' > ');
  };

  const looksLikeResultArea = (root) => {
    if (!root) return false;
    const html = (root.outerHTML || '').toLowerCase().slice(0, 4000);
    return RESULT_HINTS.some(h => html.includes(h));
  };

  const groups = [];
  const seenParents = new Set();
  const candidates = document.querySelectorAll('div, ul, ol, nav, section');
  for (const parent of candidates) {
    if (seenParents.has(parent)) continue;
    // Site menus and footer link lists are navigation, not result filters.
    if (parent.closest('header, footer, dialog, [role=dialog], [role=alertdialog], [aria-modal=true], [role=banner], [role=contentinfo], [role=menubar], [role=menu]')) continue;
    const kids = Array.from(parent.children).filter(c =>
      ['BUTTON','A','LI','DIV','SPAN'].includes(c.tagName));
    if (kids.length < 2 || kids.length > 12) continue;

    const labels = [];
    let ok = true;
    for (const k of kids) {
      const r = k.getBoundingClientRect();
      if (r.width < 8 || r.height < 8) { ok = false; break; }
      if (k.querySelector('input, textarea, select, form')) { ok = false; break; }
      const t = (k.innerText || '').trim().replace(/\s+/g, ' ');
      if (!t || t.length > 40) { ok = false; break; }
      if (SKIP_RE.test(t)) { ok = false; break; }
      const clickable = k.tagName === 'BUTTON' || k.tagName === 'A'
        || k.getAttribute('role') === 'button'
        || !!k.querySelector('button, a, [role=button]')
        || (window.getComputedStyle(k).cursor === 'pointer');
      if (!clickable) { ok = false; break; }
      labels.push(t);
    }
    if (!ok) continue;
    const numCount = labels.filter(l => /^\d+$/.test(l)).length;
    if (numCount >= labels.length - 1) continue;   // it's a pager, not filters
    // Every item a real link to another page = a menu; link discovery
    // already follows those, so clicking them here only burns time.
    const anchors = kids.map(k => k.tagName === 'A' ? k : k.querySelector('a[href]')).filter(Boolean);
    const navLike = anchors.length === kids.length && anchors.every(a => {
      const h = a.getAttribute('href') || '';
      if (!h || h.startsWith('#') || h.toLowerCase().startsWith('javascript')) return false;
      try { return new URL(a.href).pathname !== location.pathname; } catch (e) { return false; }
    });
    if (navLike) continue;
    const grandparent = parent.parentElement || parent;
    if (!looksLikeResultArea(grandparent) && !looksLikeResultArea(parent)) continue;

    seenParents.add(parent);
    groups.push({ path: cssPath(parent), labels });
    if (groups.length >= 6) break;
  }
  return groups;
}
"""


async def _discover_filter_groups(page):
    try:
        return await page.evaluate(_DISCOVER_FILTERS_JS) or []
    except Exception:
        return []


async def _click_filter_chip(page, group_path, label_idx):
    js = """
    (args) => {
      const parent = document.querySelector(args.path);
      if (!parent) return false;
      const kids = Array.from(parent.children).filter(c =>
        ['BUTTON','A','LI','DIV','SPAN'].includes(c.tagName));
      const k = kids[args.idx];
      if (!k) return false;
      const target = (k.tagName === 'BUTTON' || k.tagName === 'A')
        ? k
        : (k.querySelector('button, a, [role=button]') || k);
      target.scrollIntoView({block: 'center'});
      target.click();
      return true;
    }
    """
    try:
        return bool(await page.evaluate(js, {"path": group_path, "idx": label_idx}))
    except Exception:
        return False


_VISIBLE_TEXT_JS = r"""
() => {
  const busy = document.querySelectorAll(
    '[aria-busy="true"], [class*="spinning" i], [class*="spinner" i], [class*="skeleton" i]');
  if (Array.from(busy).some(e => e.offsetParent !== null)) return -1;
  return document.body ? document.body.innerText.length : 0;
}
"""


async def _wait_rendered(page):
    """Network idle can precede the render (client-side apps) and a spinner
    looks settled: wait until no loader is visible and the visible text stops
    changing, as long as `render_timeout` at most."""
    try:
        await page.wait_for_load_state("networkidle", timeout=CONFIG["idle_timeout"])
    except PWTimeout:
        pass
    deadline = time.monotonic() + CONFIG["render_timeout"] / 1000.0
    last, stable = None, 0
    while time.monotonic() < deadline and stable < 3:
        try:
            size = await page.evaluate(_VISIBLE_TEXT_JS)
        except Exception:
            size = None
        stable = stable + 1 if size == last and size and size > 0 else 0
        last = size
        await page.wait_for_timeout(500)


async def _wait_loaders(page):
    """Wait, at most `render_timeout`, until no spinner or skeleton is visible."""
    deadline = time.monotonic() + CONFIG["render_timeout"] / 1000.0
    while time.monotonic() < deadline:
        try:
            if await page.evaluate(_VISIBLE_TEXT_JS) != -1:
                return
        except Exception:
            pass
        await page.wait_for_timeout(250)


class _Requests:
    """Data requests a click starts. A pager highlight changes the DOM before
    the new list arrives, so wait for those requests before reading the page."""

    def __init__(self, page):
        self.page = page
        self.pending = set()

    def _start(self, request):
        if request.resource_type in ("xhr", "fetch"):
            self.pending.add(request)

    def _end(self, request):
        self.pending.discard(request)

    def __enter__(self):
        self.page.on("request", self._start)
        self.page.on("requestfinished", self._end)
        self.page.on("requestfailed", self._end)
        return self

    def __exit__(self, *exc):
        self.page.remove_listener("request", self._start)
        self.page.remove_listener("requestfinished", self._end)
        self.page.remove_listener("requestfailed", self._end)

    async def wait(self):
        """Until none is pending for 500 ms, at most `render_timeout`."""
        deadline = time.monotonic() + CONFIG["render_timeout"] / 1000.0
        quiet = 0
        while quiet < 2 and time.monotonic() < deadline:
            await self.page.wait_for_timeout(250)
            quiet = 0 if self.pending else quiet + 1
        await _wait_loaders(self.page)


async def _chip_view(page, gi, li, label, group, start_url, seen_fps, seen_lines, log_fn):
    """Open start_url fresh in `page`, click one chip and collect the views it
    reveals. Returns (views, status): status is "novel", "redundant" (the
    click changed nothing or showed nothing new) or "skip" (re-navigation or
    the click itself failed)."""
    silent_log = lambda _m: None   # noqa: E731
    try:
        await page.goto(start_url, wait_until="domcontentloaded",
                        timeout=CONFIG["page_timeout"])
        await _wait_rendered(page)
        await expand_initial(page, log_fn=silent_log)
        base_html = await page.content()
        base_fp = structural_fingerprint(base_html)
    except Exception as e:
        log_fn(f"  ⚠ filter re-nav failed: {e}")
        return [], "skip"

    with _Requests(page) as requests:
        if not await _click_filter_chip(page, group["path"], li):
            return [], "skip"
        await requests.wait()
    await _wait_rendered(page)
    html, fp, changed = await settle_after_pagination(page, base_fp, silent_log)
    if not changed or fp in seen_fps:
        return [], "redundant"

    # SPA edge case: filter chip click doesn't change URL but may reveal a
    # "+" loader under the new filtered state. Click it until the grid stops
    # growing, so per-filter offers aren't truncated.
    n_extra = await click_load_more_until_settled(page, log_fn=silent_log)
    if n_extra:
        try:
            html = await page.content()
            fp = structural_fingerprint(html)
        except Exception:
            pass
        if fp in seen_fps:
            return [], "redundant"

    seen_fps.add(fp)
    if not _is_novel(html, seen_lines):
        return [], "redundant"
    out = [(page.url, html)]
    log_fn(f"  🎛 filter [{gi}.{li}] '{label[:30]}' → new view"
           + (f" (+{n_extra} load-more)" if n_extra else ""))

    def keep(pairs):
        for su, sh in pairs:
            sfp = structural_fingerprint(sh)
            if sfp not in seen_fps:
                seen_fps.add(sfp)
                if _is_novel(sh, seen_lines):
                    out.append((su, sh))

    # Paginate under this filtered state.
    sub_url = await _paginate_by_url(page, page.url, html, fp, silent_log)
    keep(sub_url[1:])
    if len(sub_url) == 1:
        sub_click = await _paginate_by_click(page, page.url, html, fp, silent_log)
        keep(sub_click[1:])
        for su, sh in await _sweep_numbered_pages_fp(page, fp, seen_fps, silent_log,
                                                     have=len(sub_click)):
            if _is_novel(sh, seen_lines):
                out.append((su, sh))
    return out, "novel"


async def _enumerate_filter_views(page, start_url, start_fp, seen_fps, log_fn,
                                  deadline=None, seen_lines=None):
    """
    Discover filter chip groups on the current page, then run every chip in
    its own fresh tab (up to `filter_parallel_tabs` at once; see _chip_view).
    Intercepted API responses from chip views are not collected (the tabs
    have no listener). Returns (url, html) pairs for every NEW view.
    """
    groups = await _discover_filter_groups(page)
    if not groups:
        return []
    total_chips = sum(len(g.get("labels", [])) for g in groups)
    log_fn(f"  🔎 filter groups: {len(groups)} ({total_chips} chips)")

    if seen_lines is None:
        seen_lines = set()
    cap = CONFIG["max_filter_chips"]
    sem = asyncio.Semaphore(CONFIG["filter_parallel_tabs"])
    redundant = defaultdict(int)
    state = {"tried": 0, "cap": False, "late": False}
    out = []

    async def run(gi, li, label, group):
        async with sem:
            if redundant[gi] >= CONFIG["filter_stop_after"]:
                return
            if state["tried"] >= cap:
                state["cap"] = True
                return
            if deadline and time.monotonic() > deadline:
                state["late"] = True
                return
            state["tried"] += 1
            async with _get_chip_tab_sem():
                tab = None
                try:
                    tab = await _new_tab(page.context)
                    views, status = await _chip_view(tab, gi, li, label, group, start_url,
                                                     seen_fps, seen_lines, log_fn)
                except Exception as e:
                    log_fn(f"  ⚠ filter chip [{gi}.{li}] failed: {e}")
                    return
                finally:
                    if tab is not None:
                        try:
                            await tab.close()
                        except Exception:
                            pass
        if status != "novel":
            log_fn(f"  · [{gi}.{li}] '{label[:30]}' {status}")
        if status == "novel":
            redundant[gi] = 0
            out.extend(views)
        elif status == "redundant":
            redundant[gi] += 1

    await asyncio.gather(*(run(gi, li, label, g)
                           for gi, g in enumerate(groups)
                           for li, label in enumerate(g.get("labels", []))),
                         return_exceptions=True)
    if state["cap"]:
        log_fn(f"  ⏹ filter sweep cap reached ({cap})")
    if state["late"]:
        log_fn("  ⏹ filter sweep stopped: page time budget used")
    for gi, n in redundant.items():
        if n >= CONFIG["filter_stop_after"]:
            log_fn(f"  ⏭ filter group {gi}: {n} clicks in a row added nothing new, rest skipped")
    return out


async def _discover_checkbox_groups(page):
    try:
        return await page.evaluate(CHECKBOX_FILTERS_JS) or []
    except Exception:
        return []


async def _toggle_checkbox(page, group_path, cb_idx):
    try:
        return bool(await page.evaluate(CHECKBOX_TOGGLE_JS,
                                        {"path": group_path, "idx": cb_idx}))
    except Exception:
        return False


async def _checkbox_view(page, gi, li, label, group, start_url, seen_fps, seen_lines, log_fn):
    """Open start_url fresh in `page`, tick ONE checkbox of `group` (every other
    box in the group unticked, so pre-checked ones don't AND-combine) and collect
    the views it reveals. Returns (views, status) like _chip_view."""
    silent_log = lambda _m: None   # noqa: E731
    heading = group.get("heading") or f"group{gi}"
    n_labels = len(group.get("labels", []))
    try:
        await page.goto(start_url, wait_until="domcontentloaded",
                        timeout=CONFIG["page_timeout"])
        await _wait_rendered(page)
        await expand_initial(page, log_fn=silent_log)
        base_html = await page.content()
        base_fp = structural_fingerprint(base_html)
    except Exception as e:
        log_fn(f"  ⚠ checkbox re-nav failed: {e}")
        return [], "skip"

    # Re-discover on the fresh page: the DOM may have been re-rendered.
    fresh = await _discover_checkbox_groups(page)
    target = next((fg for fg in fresh
                   if fg.get("heading") == group.get("heading")
                   and len(fg.get("labels", [])) == n_labels), None)
    if not target:
        return [], "skip"
    path = target["path"]
    cur_checked = target.get("checked_initial", [])

    for i, was in enumerate(cur_checked):
        if was and i != li:
            await _toggle_checkbox(page, path, i)
            await page.wait_for_timeout(150)
    with _Requests(page) as requests:
        if not cur_checked or not cur_checked[li]:
            if not await _toggle_checkbox(page, path, li):
                return [], "skip"
        await requests.wait()
    await _wait_rendered(page)

    html, fp, changed = await settle_after_pagination(page, base_fp, silent_log)
    if not changed or fp in seen_fps:
        return [], "redundant"

    # SPA edge case: the toggle didn't change the URL but the filtered view
    # has its own "+" loader; exhaust it so the view isn't truncated.
    n_extra = await click_load_more_until_settled(page, log_fn=silent_log)
    if n_extra:
        try:
            html = await page.content()
            fp = structural_fingerprint(html)
        except Exception:
            pass
        if fp in seen_fps:
            return [], "redundant"

    seen_fps.add(fp)
    if not _is_novel(html, seen_lines):
        return [], "redundant"
    out = [(page.url, html)]
    log_fn(f"  ☑ checkbox [{heading}/{li}] '{label[:30]}' → new view"
           + (f" (+{n_extra} load-more)" if n_extra else ""))

    def keep(pairs):
        for su, sh in pairs:
            sfp = structural_fingerprint(sh)
            if sfp not in seen_fps:
                seen_fps.add(sfp)
                if _is_novel(sh, seen_lines):
                    out.append((su, sh))

    sub_url = await _paginate_by_url(page, page.url, html, fp, silent_log)
    keep(sub_url[1:])
    if len(sub_url) == 1:
        sub_click = await _paginate_by_click(page, page.url, html, fp, silent_log)
        keep(sub_click[1:])
        for su, sh in await _sweep_numbered_pages_fp(page, fp, seen_fps, silent_log,
                                                     have=len(sub_click)):
            if _is_novel(sh, seen_lines):
                out.append((su, sh))
    return out, "novel"


async def _enumerate_checkbox_filters(page, start_url, start_fp, seen_fps, log_fn,
                                      deadline=None, seen_lines=None):
    """
    For sites whose filters are <input type="checkbox"> sidebars (Mashreq
    Category sidebar — Dining / Hotel / Shopping / etc): every box runs in its
    own fresh tab (up to `filter_parallel_tabs` at once, sharing the process-wide
    `filter_tabs_total` limit with the chip sweep; see _checkbox_view). Returns
    (url, html) pairs for every NEW view.
    """
    groups = await _discover_checkbox_groups(page)
    if not groups:
        return []
    total = sum(len(g.get("labels", [])) for g in groups)
    log_fn(f"  ☑ checkbox filter groups: {len(groups)} ({total} boxes)")

    if seen_lines is None:
        seen_lines = set()
    cap = CONFIG["max_filter_chips"]
    sem = asyncio.Semaphore(CONFIG["filter_parallel_tabs"])
    redundant = defaultdict(int)
    state = {"tried": 0, "cap": False, "late": False}
    out = []
    # Nested containers report the same boxes as several groups.
    queued = set()
    jobs = []
    for gi, g in enumerate(groups):
        for li, label in enumerate(g.get("labels", [])):
            key = (g.get("heading"), label)
            # Empty labels (often an "All" toggle) are not filters.
            if (label or "").strip() and key not in queued:
                queued.add(key)
                jobs.append((gi, li, label, g))

    async def run(gi, li, label, group):
        async with sem:
            if redundant[gi] >= CONFIG["filter_stop_after"]:
                return
            if state["tried"] >= cap:
                state["cap"] = True
                return
            if deadline and time.monotonic() > deadline:
                state["late"] = True
                return
            state["tried"] += 1
            async with _get_chip_tab_sem():
                tab = None
                try:
                    tab = await _new_tab(page.context)
                    views, status = await _checkbox_view(tab, gi, li, label, group, start_url,
                                                         seen_fps, seen_lines, log_fn)
                except Exception as e:
                    log_fn(f"  ⚠ checkbox [{gi}/{li}] failed: {e}")
                    return
                finally:
                    if tab is not None:
                        try:
                            await tab.close()
                        except Exception:
                            pass
        if status != "novel":
            log_fn(f"  · [{gi}.{li}] '{label[:30]}' {status}")
        if status == "novel":
            redundant[gi] = 0
            out.extend(views)
        elif status == "redundant":
            redundant[gi] += 1

    await asyncio.gather(*(run(*job) for job in jobs), return_exceptions=True)
    if state["cap"]:
        log_fn(f"  ⏹ checkbox sweep cap reached ({cap})")
    if state["late"]:
        log_fn("  ⏹ checkbox sweep stopped: page time budget used")
    for gi, n in redundant.items():
        if n >= CONFIG["filter_stop_after"]:
            log_fn(f"  ⏭ checkbox group {gi}: {n} clicks in a row added nothing new, rest skipped")
    return out


async def paginate_and_collect_html(page, start_url, log_fn=log,
                                    skip_filter_enum=False):
    """
    Public entry point. Runs (in order):
      1. expand_initial — infinite scroll, Load-More, accordions, "+" loaders.
      2. URL-param paging.
      3. click-paging (rel=next / arrow / numbered with active marker).
      4. Fingerprint-driven numbered-page sweep (SPAs without aria-current).
      5. Last-ditch ?page=2 URL guess.
      6. Chip-filter enumeration (button/anchor filter groups).
      7. Checkbox-filter enumeration (sidebar Category / Type checkboxes).

    All strategies dedupe by structural fingerprint, so a site that paginates
    or filters without changing its URL still produces multiple distinct
    page snapshots.

    skip_filter_enum: when True, skips steps 6 and 7 entirely. The Hydrator
    sets this for URLs classified as LEAF — a single-deal detail page has no
    filter sidebar to enumerate, and discovery alone costs a JS evaluate +
    O(N) DOM walks per page.
    """
    deadline = time.monotonic() + CONFIG["page_expand_budget_s"]
    load_more_clicked = False
    await _wait_rendered(page)
    try:
        load_more_clicked = await expand_initial(page, log_fn)
    except Exception as e:
        log_fn(f"  ⚠ expand_initial failed: {e}")

    try:
        start_html = await page.content()
    except Exception:
        start_html = ""
    start_fp = structural_fingerprint(start_html)

    log_fn(f"  📄 page 1: {start_url[:80]}")

    all_pages = [(start_url, start_html)]
    seen_fps = {start_fp}

    url_pages = await _paginate_by_url(page, start_url, start_html, start_fp, log_fn)
    for u, h in url_pages[1:]:
        fp = structural_fingerprint(h)
        if fp not in seen_fps:
            seen_fps.add(fp)
            all_pages.append((u, h))

    if len(all_pages) == 1:
        click_pages = await _paginate_by_click(page, start_url, start_html, start_fp, log_fn)
        for u, h in click_pages[1:]:
            fp = structural_fingerprint(h)
            if fp not in seen_fps:
                seen_fps.add(fp)
                all_pages.append((u, h))

    if len(all_pages) == 1:
        try:
            cur_html = await page.content()
            cur_fp = structural_fingerprint(cur_html)
        except Exception:
            cur_fp = start_fp
        sweep_pages = await _sweep_numbered_pages_fp(page, cur_fp, seen_fps, log_fn)
        all_pages.extend(sweep_pages)

    if len(all_pages) == 1 and not load_more_clicked:
        candidate = _first_url_with_page_param(start_url)
        if candidate:
            try:
                resp = await page.goto(candidate, wait_until="domcontentloaded",
                                       timeout=CONFIG["page_timeout"])
                if resp and resp.status < 400:
                    html, fp, changed = await settle_after_pagination(page, start_fp, log_fn)
                    if changed and fp not in seen_fps:
                        seen_fps.add(fp)
                        all_pages.append((candidate, html))
                        log_fn(f"  📄 (guessed-param) page 2: {candidate[:80]}")
            except Exception:
                pass
    elif len(all_pages) == 1 and load_more_clicked:
        log_fn("  ⏭ skipping last-ditch ?page=2 (infinite-scroll site)")

    seen_lines = set()
    for _u, _h in all_pages:
        _is_novel(_h, seen_lines)

    if skip_filter_enum:
        log_fn(f"  ⏭ filter/checkbox enum skipped (LEAF page)")
    if CONFIG.get("enable_filter_enum", True) and not skip_filter_enum:
        # The paging attempts above can leave the tab elsewhere (a guessed
        # ?page=2, a click that navigated); filters are discovered on this tab.
        try:
            if (page.url != start_url
                    or structural_fingerprint(await page.content()) != start_fp):
                await page.goto(start_url, wait_until="domcontentloaded",
                                timeout=CONFIG["page_timeout"])
                await _wait_rendered(page)
                await expand_initial(page, log_fn=lambda _m: None)
        except Exception as e:
            log_fn(f"  ⚠ could not return to start page: {e}")
        try:
            filter_pages = await _enumerate_filter_views(
                page, start_url, start_fp, seen_fps, log_fn, deadline, seen_lines,
            )
            all_pages.extend(filter_pages)
        except Exception as e:
            log_fn(f"  ⚠ filter enumeration failed: {e}")

        try:
            cb_pages = await _enumerate_checkbox_filters(
                page, start_url, start_fp, seen_fps, log_fn, deadline, seen_lines,
            )
            all_pages.extend(cb_pages)
        except Exception as e:
            log_fn(f"  ⚠ checkbox enumeration failed: {e}")

    log_fn(f"  ✓ collected {len(all_pages)} distinct page snapshot(s)")
    return all_pages


# ========================= PAGE PARSING HELPERS =========================

def extract_links_with_context(soup, base_url):
    seen = set()
    items = []
    for a in soup.find_all("a", href=True):
        full = urljoin(base_url, a["href"])
        if SKIP.search(full):
            continue
        n = norm_url(full)
        if n in seen:
            continue
        seen.add(n)
        items.append({"url": full, "text": clean_text(a.get_text())[:100]})
    return items


_MAP_URL = re.compile(
    r"google\.[a-z.]+/maps|maps\.google\.|maps\.app\.goo\.gl|goo\.gl/maps|"
    r"waze\.com|maps\.apple\.com", re.I)


def _text_around(tag):
    """Text of the nearest ancestor that says more than the link itself."""
    own = clean_text(tag.get_text(" "))
    node = tag.parent
    while node is not None and node.name not in ("body", "[document]", "html"):
        text = clean_text(node.get_text(" "))
        if len(text) > len(own) + 3:
            return text[:160]
        node = node.parent
    return own[:160]


def _json_ld_places(node, found):
    if isinstance(node, dict):
        if isinstance(node.get("geo"), dict):
            found.append({k: node[k] for k in ("name", "address", "geo") if k in node})
        for child in node.values():
            _json_ld_places(child, found)
    elif isinstance(node, list):
        for child in node:
            _json_ld_places(child, found)


def _find_map_links(soup):
    """Map links, map embeds, data-lat attributes and JSON-LD geo, each with
    the text around it: the only exact source of an outlet's position."""
    found = []
    for tag in soup.find_all(["a", "iframe"]):
        link = tag.get("href") or tag.get("src") or tag.get("data-src") or ""
        if _MAP_URL.search(link):
            found.append({"map": link[:400], "near": _text_around(tag)})
    for tag in soup.find_all(True):
        lat = tag.get("data-lat") or tag.get("data-latitude")
        lon = (tag.get("data-lng") or tag.get("data-lon") or tag.get("data-long")
               or tag.get("data-longitude"))
        if lat and lon:
            found.append({"lat": lat, "lon": lon, "near": _text_around(tag)})
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            _json_ld_places(json.loads(tag.get_text()), found)
        except ValueError:
            pass
    return found[:100]


def build_page_snapshot(soup, url):
    title = clean_text(soup.title.get_text()) if soup.title else ""
    map_links = _find_map_links(soup)
    for tag in soup(["script", "style", "noscript", "nav"]):
        tag.decompose()
    # Offer cards use <header>/<footer> for their title and validity, so only
    # ones that are site chrome (mostly links) are dropped.
    for tag in soup(["header", "footer"]):
        if not tag.decomposed and len(tag.find_all("a", href=True)) >= 5:
            tag.decompose()

    headings = []
    for lvl in ("h1", "h2", "h3", "h4"):
        for h in soup.find_all(lvl)[:15]:
            t = clean_text(h.get_text())
            if t and len(t) < 300:
                headings.append({"level": lvl, "text": t})

    # The whole body: offers sit outside <main>, in <aside>, or one per <article>.
    body = soup.body or soup
    # One line per block keeps neighbouring offer cards apart for the model.
    lines = (clean_text(x) for x in body.get_text(separator="\n").split("\n"))
    text = "\n".join(x for x in lines if x)

    images = []
    BAD = {"logo", "icon", "sprite", "pixel", "track", "blank", "spacer"}
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src:
            continue
        full = urljoin(url, src)
        if any(b in full.lower() for b in BAD):
            continue
        images.append(full)
        if len(images) >= 20:
            break

    cta = []
    CTA_TEXTS = {
        "shop now", "redeem", "book now", "buy now", "visit website",
        "apply now", "get offer", "claim", "order now", "avail",
        "view details", "learn more", "know more",
    }
    for a in soup.find_all("a", href=True):
        t = clean_text(a.get_text()).lower()
        if t in CTA_TEXTS:
            full = urljoin(url, a["href"])
            if not SKIP.search(full):
                cta.append({"url": full, "text": t})
        if len(cta) >= 20:
            break

    return {
        "title": title,
        "text": text[:CONFIG.get("snapshot_text_cap", 50000)],
        "headings": headings,
        "images": images,
        "cta_links": cta,
        "map_links": map_links,
    }


# ========================= STAGE 1: CRAWL + CLASSIFY =========================

class URLCollector:
    """
    v5: carries a set of card_names per URL and dedups URLs GLOBALLY across
    every seed card so shared pages aren't re-crawled.
    """

    def __init__(self, seeds, query):
        # seeds: list of (url, card_name) tuples
        self.seeds = seeds
        self.query = query
        self.domain = site_root(seeds[0][0])
        self.visited = set()
        self.vlock = asyncio.Lock()
        self.queue = asyncio.Queue()
        self.discovered = {}     # norm_url -> {"url":..., "text":..., "found_on":...}
        self.url_to_cards = defaultdict(set)  # norm_url -> {card_name, ...}
        self.dlock = asyncio.Lock()
        # Stage 1 fills `extract_urls` (shared set); pages in it are Stage 2
        # inputs, so their snapshots are kept here and Stage 2 skips the
        # second browser visit.
        self.extract_urls = set()
        self.snapshots = {}      # norm_url -> ([(page_url, snapshot)], api_bucket)

    async def try_visit(self, url):
        n = norm_url(url)
        async with self.vlock:
            if n in self.visited or len(self.visited) >= CONFIG["max_pages"]:
                return False
            self.visited.add(n)
            return True

    def ok(self, url):
        if not url or SKIP.search(url):
            return False
        if CONFIG["same_domain"] and not same_domain(url, self.domain):
            return False
        return True

    async def add_discovered(self, item, card_names):
        async with self.dlock:
            n = norm_url(item["url"])
            if n not in self.discovered:
                self.discovered[n] = item
            self.url_to_cards[n].update(card_names)

    async def worker(self, wid, page):
        while True:
            async with self.vlock:
                if len(self.visited) >= CONFIG["max_pages"]:
                    break
            try:
                url, card_names = await asyncio.wait_for(
                    self.queue.get(), timeout=8.0
                )
            except asyncio.TimeoutError:
                break
            if not await self.try_visit(url):
                self.queue.task_done()
                continue

            log(f"[T{wid}][{len(self.visited)}] {url[:90]}  cards={sorted(card_names)}")
            api_bucket = []
            listener = attach_api_listeners(page, api_bucket, log)
            try:
                await page.goto(url, wait_until="domcontentloaded",
                                timeout=CONFIG["page_timeout"])
                try:
                    await page.wait_for_load_state("networkidle",
                                                   timeout=CONFIG["idle_timeout"])
                except PWTimeout:
                    pass
                pages_html = await paginate_and_collect_html(page, url, log)
                if norm_url(url) in self.extract_urls and pages_html:
                    self.snapshots[norm_url(url)] = (
                        [(_u, build_page_snapshot(BeautifulSoup(_h, "html.parser"), _u))
                         for _u, _h in pages_html],
                        list(api_bucket),
                    )
                for _url, html in pages_html:
                    soup = BeautifulSoup(html, "html.parser")
                    for item in extract_links_with_context(soup, _url):
                        if not self.ok(item["url"]):
                            continue
                        if len(self.discovered) >= CONFIG["max_url_list"]:
                            break
                        item["found_on"] = _url
                        await self.add_discovered(item, card_names)
                # Also tag the page itself with the cards that reached it
                async with self.dlock:
                    self.url_to_cards[norm_url(url)].update(card_names)
            except Exception as e:
                log(f"[T{wid}] ✗ {e}")
            finally:
                try:
                    page.remove_listener("response", listener)
                except Exception:
                    pass
                self.queue.task_done()
            await page.wait_for_timeout(CONFIG["delay_ms"])

    async def crawl_batch(self, seed_pairs):
        """seed_pairs: [(url, {card_names})]"""
        for u, cards in seed_pairs:
            if self.ok(u) and norm_url(u) not in self.visited:
                await self.queue.put((u, set(cards)))

        if self.queue.empty():
            return list(self.discovered.values())

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=CONFIG["headless"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent=CONFIG["user_agent"],
                viewport={"width": 1366, "height": 900},
            )
            _guard_context(ctx)
            tabs = [await _new_tab(ctx) for _ in range(CONFIG["parallel_tabs"])]
            workers = [asyncio.create_task(self.worker(i, tabs[i]))
                       for i in range(CONFIG["parallel_tabs"])]
            await asyncio.gather(*workers)
            await browser.close()

        return list(self.discovered.values())


async def stage1_crawl_and_classify(seeds, query, max_iterations=3, card_filter=""):
    """
    seeds: [(url, card_name), ...]
    Returns (extract_urls_sorted, branch_urls_sorted, url_to_cards_dict,
             leaf_only_urls_set, snapshots) — leaf_only is the subset of extract_urls
             that were classified strictly LEAF (not BOTH). Used by the
             Hydrator to skip filter/checkbox enumeration on detail pages.
             snapshots holds the page snapshots of extract URLs Stage 1
             already visited, so the Hydrator does not load them again.
    """
    collector = URLCollector(seeds, query)
    classifications = {}
    extract_urls = collector.extract_urls
    branch_urls = set()

    # Initial seed → queue (each seed is its own card)
    initial = [(u, {c}) for (u, c) in seeds]
    for u, c in seeds:
        extract_urls.add(norm_url(u))
        collector.url_to_cards[norm_url(u)].add(c)
    seed_pairs = initial

    for it in range(max_iterations):
        log(f"\n--- Stage 1 iteration {it + 1} ---")
        items = await collector.crawl_batch(seed_pairs)
        log(f"Discovered total: {len(items)} URLs (visited {len(collector.visited)})")

        unseen = [it_ for it_ in items if it_["url"] not in classifications]
        if not unseen:
            log("No new URLs to classify — done.")
            break

        log(f"Classifying {len(unseen)} new URLs with router...")
        new_class = await llm_classify_urls(query, unseen, log, card_filter)
        classifications.update(new_class)

        next_seeds = []
        for url, cls in new_class.items():
            n = norm_url(url)
            if cls in ("LEAF", "BOTH"):
                extract_urls.add(n)
            if cls in ("BRANCH", "BOTH"):
                branch_urls.add(n)
                if n not in collector.visited:
                    cards_for_this = collector.url_to_cards.get(n, set())
                    next_seeds.append((url, set(cards_for_this)))

        log(f"Extract set: {len(extract_urls)} | Branches to re-crawl: {len(next_seeds)}")

        if not next_seeds:
            log("No new BRANCH pages to crawl — done.")
            break
        seed_pairs = next_seeds[:50]

    url_to_cards = {k: sorted(v) for k, v in collector.url_to_cards.items()}
    leaf_only = {norm_url(u) for u, c in classifications.items() if c == "LEAF"}
    kept = {n: v for n, v in collector.snapshots.items() if n in extract_urls}
    return sorted(extract_urls), sorted(branch_urls), url_to_cards, leaf_only, kept


# ========================= STAGE 2: HYDRATE =========================

class Hydrator:
    def __init__(self, urls, query, url_to_cards,
                 all_input_cards, fanout_mode, card_filter="",
                 program_name="", tier="",
                 hydration_opts=None, leaf_only_urls=None, preloaded=None):
        self.urls = urls
        self.query = query
        self.url_to_cards = url_to_cards      # norm_url -> [card_name,...]
        self.all_input_cards = all_input_cards  # set of every card in the input
        self.fanout_mode = fanout_mode        # "all_input" | "crawl_set"
        self.card_filter = card_filter        # if set, only emit deals for this card
        self.program_name = program_name      # loyalty program ("U by Emaar", ...)
        self.tier = tier                      # tier within the program ("Silver", ...)
        # Set of norm_url() values classified strictly as LEAF (not BOTH).
        # Used to skip filter/checkbox enumeration on detail pages.
        self.leaf_only_urls = leaf_only_urls or set()
        # norm_url -> ([(page_url, snapshot)], api_bucket) from Stage 1
        self.preloaded = preloaded or {}
        # When provided, each record is mapped to the Benefits Go-struct
        # shape *before* being written to output.json — so the on-disk
        # file matches the API response format exactly. Dedup still runs
        # against the RAW record (record_hash uses raw field names), so
        # we keep the raw rec around for hashing, then hydrate just before
        # serialization.
        self.hydration_opts = hydration_opts  # None or dict for _hydrate_one
        self.queue = asyncio.Queue()
        self.rlock = asyncio.Lock()
        self.count = 0
        self.seen_hashes = set()
        self._first = True
        with open(str(out_path("output_file")), "w", encoding="utf-8") as f:
            f.write("[\n")

    async def append_records(self, records):
        written = 0
        async with self.rlock:
            with open(str(out_path("output_file")), "a", encoding="utf-8") as f:
                for rec in records:
                    h = record_hash(rec)
                    if h in self.seen_hashes:
                        continue
                    self.seen_hashes.add(h)
                    out_rec = rec
                    if self.hydration_opts:
                        out_rec = _hydrate_one(rec, **self.hydration_opts)
                        # read by Stage 3, removed before the job returns
                        out_rec["_is_chain"] = bool(rec.get("is_chain"))
                    if not self._first:
                        f.write(",\n")
                    json.dump(out_rec, f, ensure_ascii=False, indent=2)
                    self._first = False
                    self.count += 1
                    written += 1
            if written and self.count % 10 < written:
                log(f"  💾 {self.count} unique records saved")
        return written

    async def worker(self, wid, page):
        while True:
            try:
                url = await asyncio.wait_for(self.queue.get(), timeout=5.0)
            except asyncio.TimeoutError:
                break

            page_card_hints = set(self.url_to_cards.get(norm_url(url), []))
            log(f"[H{wid}][{self.count}] {url[:80]} hints={sorted(page_card_hints)}")

            api_bucket = []
            listener = attach_api_listeners(page, api_bucket, log)
            try:
                cached = self.preloaded.pop(norm_url(url), None)
                if cached:
                    snaps, api_bucket = cached
                    log(f"  ♻ reusing {len(snaps)} snapshot(s) from Stage 1, no second visit")
                else:
                    await page.goto(url, wait_until="domcontentloaded",
                                    timeout=CONFIG["page_timeout"])
                    try:
                        await page.wait_for_load_state("networkidle",
                                                       timeout=CONFIG["idle_timeout"])
                    except PWTimeout:
                        pass
                # LEAF pages (a page about ONE specific deal) never have a
                # filter sidebar to enumerate — skip that whole step so we
                # don't waste minutes re-clicking checkboxes on /offer-
                # details pages. BRANCH/BOTH still get full filter enum.
                if not cached:
                    skip_enum = norm_url(url) in (self.leaf_only_urls or set())
                    pages_html = await paginate_and_collect_html(
                        page, url, log, skip_filter_enum=skip_enum,
                    )
                    snaps = [(u, build_page_snapshot(BeautifulSoup(h, "html.parser"), u))
                             for (u, h) in pages_html]
                if api_bucket:
                    log(f"  ⚡ {len(api_bucket)} API response(s) captured")

                # Fan out per-snapshot LLM extraction. Each snapshot is an
                # independent extractor call so we run them concurrently
                # behind the global semaphore (CONFIG.llm_extract_concurrency).
                # Was serial → on a 33-snapshot offers page this single
                # change cuts ~5min/URL to ~30-60s/URL.
                sem = _get_extract_sem()
                async def _extract_one(page_url, snap):
                    snap["api_data"] = api_bucket
                    async with sem:
                        return await asyncio.to_thread(
                            extract_with_llm, page_url, snap, self.query,
                            page_card_hints, self.all_input_cards,
                            self.fanout_mode, log, self.card_filter,
                            self.program_name, self.tier,
                        )
                snap_results = await asyncio.gather(
                    *(_extract_one(u, sn) for (u, sn) in snaps),
                    return_exceptions=True,
                )
                all_records = []
                for r in snap_results:
                    if isinstance(r, Exception):
                        log(f"  ⚠ snapshot extraction failed: {r}")
                        continue
                    all_records.extend(r)

                if all_records:
                    written = await self.append_records(all_records)
                    log(f"  → +{written} new records from {len(snaps)} page(s) "
                        f"(total {self.count})")
            except Exception as e:
                log(f"[H{wid}] ✗ {e}")
            finally:
                try:
                    page.remove_listener("response", listener)
                except Exception:
                    pass
                self.queue.task_done()
            await page.wait_for_timeout(CONFIG["delay_ms"])

    async def run(self):
        for u in self.urls:
            await self.queue.put(u)

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=CONFIG["headless"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent=CONFIG["user_agent"],
                viewport={"width": 1366, "height": 900},
            )
            _guard_context(ctx)
            tabs = [await _new_tab(ctx) for _ in range(CONFIG["parallel_tabs"])]
            workers = [asyncio.create_task(self.worker(i, tabs[i]))
                       for i in range(CONFIG["parallel_tabs"])]
            await asyncio.gather(*workers)
            await browser.close()

        with open(str(out_path("output_file")), "a", encoding="utf-8") as f:
            f.write("\n]\n")


# ========================= MAIN =========================

def _load_seeds(args):
    """Return a list of (url, card_name) tuples from either --url or --cards."""
    if args.cards:
        data = json.loads(Path(args.cards).read_text(encoding="utf-8"))
        seeds = []
        for row in data:
            u = row.get("url")
            c = row.get("card_name") or ""
            if u:
                seeds.append((u, c))
        if not seeds:
            print("ERROR: cards.json had no usable entries")
            sys.exit(1)
        return seeds
    if args.url:
        return [(args.url, args.card_name or "")]
    print("ERROR: provide either --url or --cards")
    sys.exit(1)


async def run_scrape(*, seeds, query, output_dir=None,
                     max_iterations=3, max_pagination=None,
                     fanout_mode="all_input", card_filter="",
                     program_name="", tier="",
                     hydration_opts=None,
                     enrich_serper=True, serper_api_key=None,
                     headless=True, skip_crawl=False, skip_hydrate=False):
    """
    Programmatic entry point — used by both the CLI and the API.

    Each call binds its own output_dir / log file / llm-stats dict via
    contextvars, so concurrent run_scrape() calls in the same process
    write to disjoint files and accumulate stats independently.

    Returns: (records: list[dict], stats: dict).
    The records are the raw EMPTY_RECORD-shaped dicts written to
    output.json — caller can hydrate_to_benefits() them.
    """
    if output_dir is None:
        output_dir = Path(tempfile.mkdtemp(prefix="scrape-"))
    else:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

    # Per-job context. Each variable is scoped to this coroutine's task and
    # everything it awaits — sibling run_scrape() coroutines see their own.
    _output_dir_var.set(str(output_dir))
    job_stats = {"router_calls": 0, "extractor_calls": 0,
                 "in_tokens": 0, "out_tokens": 0}
    _llm_stats_var.set(job_stats)

    log_fp = open(output_dir / CONFIG["log_file"], "w", encoding="utf-8")
    _log_fp_var.set(log_fp)
    t0 = time.time()

    try:
        if not os.environ.get("XAI_API_KEY"):
            raise RuntimeError("XAI_API_KEY environment variable not set")

        all_input_cards = {c for (_, c) in seeds if c}
        if not card_filter and len(all_input_cards) == 1:
            # One card in the request: deals the page ties to another card
            # must not be stamped with this card's id.
            card_filter = next(iter(all_input_cards))
        log(f"Output dir:   {output_dir}")
        log(f"Seeds:        {seeds}")
        log(f"Input cards:  {sorted(all_input_cards)}")
        log(f"Fan-out:      {fanout_mode}")
        if card_filter:
            log(f"🎯 Card filter active: only deals for '{card_filter}' will be saved")
        if program_name or tier:
            log(f"🏷 Loyalty context: program='{program_name}' tier='{tier}'"
                + (" (inclusive lower tiers)" if tier else ""))

        # ---- STAGE 1 ----
        preloaded = {}
        leaf_only_set = set()  # strictly-LEAF urls (vs BOTH); used to skip
                               # filter enum on detail pages in Stage 2.
        if not skip_crawl:
            log(f"\n{'=' * 60}\nSTAGE 1: CRAWL + CLASSIFY\n{'=' * 60}")
            log(f"Query:  {query}")
            leaf_urls, branch_urls, url_to_cards, leaf_only_set, preloaded = await stage1_crawl_and_classify(
                seeds, query, max_iterations=max_iterations, card_filter=card_filter,
            )
            (output_dir / CONFIG["leaf_file"]).write_text(
                json.dumps(leaf_urls, indent=2, ensure_ascii=False), encoding="utf-8")
            (output_dir / CONFIG["branch_file"]).write_text(
                json.dumps(branch_urls, indent=2, ensure_ascii=False), encoding="utf-8")
            (output_dir / CONFIG["cards_map_file"]).write_text(
                json.dumps(url_to_cards, indent=2, ensure_ascii=False), encoding="utf-8")
            # Persist leaf-only set so --skip-crawl reruns keep the filter-
            # enum optimization. Sidecar file; safe to delete to fall back.
            (output_dir / "urls_leaf_only.json").write_text(
                json.dumps(sorted(leaf_only_set), indent=2, ensure_ascii=False),
                encoding="utf-8")
            log(f"✓ Stage 1: {len(leaf_urls)} leaf, {len(branch_urls)} branch, "
                f"{len(leaf_only_set)} leaf-only (filter enum skipped)")
            final_urls = leaf_urls
        else:
            final_urls = json.loads((output_dir / CONFIG["leaf_file"]).read_text())
            url_to_cards_path = output_dir / CONFIG["cards_map_file"]
            url_to_cards = (json.loads(url_to_cards_path.read_text())
                            if url_to_cards_path.exists() else {})
            leaf_only_path = output_dir / "urls_leaf_only.json"
            if leaf_only_path.exists():
                leaf_only_set = set(json.loads(leaf_only_path.read_text()))
            log(f"Loaded {len(final_urls)} URLs / {len(url_to_cards)} mappings from disk")

        # ---- STAGE 2 ----
        if not skip_hydrate and final_urls:
            log(f"\n{'=' * 60}\nSTAGE 2: BATCH EXTRACT\n{'=' * 60}")
            log(f"URLs:       {len(final_urls)}")
            log(f"Parallel tabs: {CONFIG['parallel_tabs']}  |  "
                f"LLM concurrency: {CONFIG.get('llm_extract_concurrency', 8)}  |  "
                f"Model: {CONFIG['extractor_model']}")
            hyd = Hydrator(final_urls, query, url_to_cards,
                           all_input_cards, fanout_mode,
                           card_filter=card_filter,
                           program_name=program_name, tier=tier,
                           hydration_opts=hydration_opts,
                           leaf_only_urls=leaf_only_set,
                           preloaded=preloaded)
            await hyd.run()
            log(f"✓ Stage 2 done. {hyd.count} records → {out_path('output_file')}")

        # ---- Load results ----
        out_file = output_dir / CONFIG["output_file"]
        records = json.loads(out_file.read_text()) if out_file.exists() else []
        before = len(records)
        records = await merge_reworded_duplicates(records, log)
        if len(records) < before:
            out_file.write_text(json.dumps(records, indent=2, ensure_ascii=False),
                                encoding="utf-8")

        # ---- STAGE 3: image check + Serper geo, run in parallel ----
        # They touch different fields (merchant_image_url/image_ok vs
        # benefit_latitude/longitude) of the same record dicts, in place.
        # Only runs when hydration_opts was provided (records are in the
        # Benefits-shaped format). Serper also needs the caller not to
        # have disabled it and an API key.
        if hydration_opts and records:
            import imagecheck as _imagecheck
            stage3 = [_imagecheck.validate_records(records, log_fn=log)]
            if enrich_serper:
                import serper as _serper
                api_key = (serper_api_key or _serper.get_api_key())
                if api_key:
                    log(f"\n{'=' * 60}\nSTAGE 3: IMAGE CHECK + SERPER GEO\n{'=' * 60}")
                    def verify(system, user):
                        return parse_json(llm_call(
                            CONFIG["extractor_model"], system, user, 4000))
                    stage3.append(_serper.enrich_records(
                        records, api_key=api_key, log_fn=log, verify_fn=verify))
                else:
                    log("  ⏭ Serper enrichment skipped (SERPER_API_KEY not set)")
            await asyncio.gather(*stage3)
            for record in records:
                record.pop("_is_chain", None)
            # Persist back so the on-disk file matches what the API returns.
            out_file.write_text(
                json.dumps(records, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

        elapsed = time.time() - t0
        cost_hi = (job_stats["in_tokens"] * 3.0 + job_stats["out_tokens"] * 15.0) / 1_000_000
        cost_lo = (job_stats["in_tokens"] * 0.2 + job_stats["out_tokens"] * 0.5) / 1_000_000
        stats = {
            **job_stats,
            "elapsed_seconds":   round(elapsed, 1),
            "records":           len(records),
            "output_dir":        str(output_dir),
            "cost_estimate_usd": {"low": round(cost_lo, 4), "high": round(cost_hi, 4)},
        }
        log(f"\n{'=' * 60}\nSUMMARY\n{'=' * 60}")
        log(f"Total time:       {elapsed:.0f}s ({elapsed / 60:.1f} min)")
        log(f"Router calls:     {job_stats['router_calls']}")
        log(f"Extractor calls:  {job_stats['extractor_calls']}")
        log(f"Tokens (in/out):  {job_stats['in_tokens']:,} / {job_stats['out_tokens']:,}")
        log(f"Est. cost:        ${cost_lo:.2f} – ${cost_hi:.2f}")
        return records, stats
    finally:
        try:
            log_fp.close()
        except Exception:
            pass


def _derive_merchant(r):
    """
    Always return a non-empty merchant string. Fallback chain:
      1. r["merchant_name"]  — what the LLM extracted (the common case)
      2. cleaned r["title"]  — strip offer-y leaders ("Dine at X" → "X")
         using the same clean_title() Serper uses
      3. r["source_url"] hostname — last-resort, e.g. ubyemaar.com → Ubyemaar
      4. "Unknown" — never return ""
    """
    m = (r.get("merchant_name") or "").strip()
    if m:
        return m

    title = (r.get("title") or "").strip()
    if title:
        try:
            from serper import clean_title
            cleaned = clean_title(title).strip()
            if cleaned:
                return cleaned
        except Exception:
            pass
        # serper unavailable — at least return the raw title
        return title

    src = (r.get("source_url") or "").strip()
    if src:
        try:
            from urllib.parse import urlparse
            host = urlparse(src).netloc.lower().replace("www.", "")
            short = host.split(".")[0]
            if short:
                return short.capitalize()
        except Exception:
            pass

    return "Unknown"


def _to_seconds(value):
    value = int(value or 0)
    return value // 1000 if value > 100_000_000_000 else value


def _hydrate_one(r, *, card_id, bank_id, scrape_type, valid_from, valid_until, now_ms):
    """Map ONE raw extractor record to the Benefits Go-struct shape.

    valid_from / valid_until come out in unix epoch SECONDS, which the
    consumer stores and compares; created_at / updated_at stay ms. Priority:
      1. Per-record value parsed from the page (ms by the time we reach
         hydration — _clean_and_fanout normalized it).
      2. Request-level fallback passed by the caller.
      3. 0 when both are missing.
    """
    page_from  = int(r.get("valid_from")  or 0)
    page_until = int(r.get("valid_until") or 0)
    return {
        "card_id":            card_id,
        "title":              r.get("title", "") or "",
        "merchant":           _derive_merchant(r),
        "merchant_image_url": r.get("image_url", "") or "",
        "benefit_type":       r.get("benefit_type", "") or "",
        "category":           r.get("category", "") or "",
        "value":              r.get("value", "") or "",
        "bank_id":            bank_id,
        "location":           r.get("location", "") or "",
        "source_url":         r.get("source_url", "") or "",
        "benefits_url":       r.get("benefit_url", "") or r.get("source_url", "") or "",
        "description":        r.get("description", "") or "",
        "terms":              r.get("terms", "") or "",
        "scrape_type":        scrape_type,
        "benefit_latitude":   float(r.get("benefit_latitude") or 0),
        "benefit_longitude":  float(r.get("benefit_longitude") or 0),
        "valid_from":         _to_seconds(page_from  or valid_from),
        "valid_until":        _to_seconds(page_until or valid_until),
        "created_at":         int(now_ms),
        "updated_at":         int(now_ms),
    }


def hydrate_to_benefits(records, *, card_id, bank_id,
                        scrape_type="auto",
                        valid_from=0, valid_until=0,
                        now_ms=None):
    """
    Map raw extractor records to the Benefits Go-struct shape (BSON tags
    used as JSON keys). Drops the extra crawler fields (card_name,
    needs_geocoding, is_chain) that have no Benefits column.

    valid_from / valid_until are int64 epoch seconds; now_ms defaults to current
    wall-clock for created_at / updated_at.
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    opts = dict(card_id=card_id, bank_id=bank_id, scrape_type=scrape_type,
                valid_from=valid_from, valid_until=valid_until, now_ms=now_ms)
    return [_hydrate_one(r, **opts) for r in records]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="Single start URL")
    ap.add_argument("--card-name", default="", help="Card name for single URL mode")
    ap.add_argument("--cards", help="Path to cards.json for multi-card mode")
    ap.add_argument("--query", required=True, help="What you're looking for")
    ap.add_argument("--skip-crawl", action="store_true")
    ap.add_argument("--skip-hydrate", action="store_true")
    ap.add_argument("--max-iterations", type=int, default=3)
    ap.add_argument("--max-pagination", type=int,
                    default=CONFIG["max_pagination_pages"])
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--fanout-mode", choices=["all_input", "crawl_set"],
                    default="all_input",
                    help="How to tag deals whose page doesn't name a card. "
                         "'all_input' (default) = emit one record per card in "
                         "the input list; 'crawl_set' = only cards whose BFS "
                         "path actually reached that URL.")
    ap.add_argument("--card-filter", default="",
                    help="If set, only extract deals for this specific card "
                         "(case-insensitive substring match). The LLM is "
                         "instructed to skip deals tied to other cards, and "
                         "any leaked records are dropped in post-processing. "
                         "Universal/un-gated deals are kept and tagged with "
                         "this card name.")
    ap.add_argument("--program-name", default="",
                    help="Loyalty program name (e.g. 'U by Emaar'). Used as "
                         "context for the LLM and combined with --tier for "
                         "tier-aware extraction.")
    ap.add_argument("--tier", default="",
                    help="Tier within the loyalty program (e.g. 'Silver', "
                         "'Gold'). When set, the LLM returns benefits "
                         "applicable to this tier and lower tiers "
                         "(inclusive hierarchy); strictly higher-tier "
                         "benefits are dropped.")
    ap.add_argument("--no-enrich", action="store_true",
                    help="Skip the post-hydration Serper enrichment step "
                         "(geo + missing image backfill).")
    args = ap.parse_args()

    CONFIG["max_pagination_pages"] = args.max_pagination
    if args.headful:
        CONFIG["headless"] = False

    if not os.environ.get("XAI_API_KEY"):
        print("ERROR: set XAI_API_KEY")
        sys.exit(1)

    seeds = _load_seeds(args)
    # CLI writes artifacts to cwd — pass output_dir="." so run_scrape's
    # contextvar lookup resolves leaf/branch/output to the working dir.
    await run_scrape(
        seeds=seeds,
        query=args.query,
        output_dir=".",
        max_iterations=args.max_iterations,
        fanout_mode=args.fanout_mode,
        card_filter=args.card_filter,
        program_name=args.program_name,
        tier=args.tier,
        enrich_serper=not args.no_enrich,
        skip_crawl=args.skip_crawl,
        skip_hydrate=args.skip_hydrate,
    )


if __name__ == "__main__":
    asyncio.run(main())


   