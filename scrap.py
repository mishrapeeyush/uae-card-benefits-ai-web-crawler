"""
LLM-Guided Universal Scraper — xAI / Grok Edition
==================================================
Two-stage design:
  STAGE 1 — CRAWL: Discover URLs, use Grok to filter which to visit
  STAGE 2 — HYDRATE: Visit kept URLs, use Grok to extract structured fields

Uses xAI's OpenAI-compatible API:
  - Router:    grok-4-1-fast   ($0.20/$0.50 per 1M tokens, 2M context)
  - Extractor: grok-4          ($3/$15 per 1M tokens, strong reasoning)

Setup:
    pip install playwright beautifulsoup4 openai
    playwright install chromium
    export XAI_API_KEY=xai-...

Run:
    python scraper.py "https://www.emiratesnbd.com/en/deals" \
        --query "credit card deals, offers, discounts, cashback"

Outputs:
    urls_to_hydrate.json  — Stage 1: filtered URL list
    output.json           — Stage 2: structured records (appended live)
    run.log               — progress log
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

try:
    from openai import OpenAI
except ImportError:
    print("ERROR: pip install openai")
    sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ========================= CONFIG =========================

CONFIG = {
    # Crawling
    "parallel_tabs":      6,
    "max_pages":          500,
    "scroll_rounds":      8,
    "page_timeout":       15000,
    "idle_timeout":       4000,
    "delay_ms":           300,
    "headless":           True,
    "same_domain":        True,

    # xAI models
    "router_model":       "grok-4-1-fast",   # cheap ($0.20/$0.50) + 2M context
    "router_batch_size":  25,                # URLs per LLM router call
    "extractor_model":    "grok-4",          # stronger reasoning for extraction
    "max_url_list":       1500,

    # Files
    "urls_file":          "urls_to_hydrate.json",
    "output_file":        "output.json",
    "log_file":           "run.log",

    # HTTP
    "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/122.0.0.0 Safari/537.36"),

    # xAI endpoint
    "xai_base_url":       "https://api.x.ai/v1",
}

SKIP = re.compile(
    r"\.(pdf|zip|jpg|jpeg|png|gif|webp|svg|mp4|mp3|exe|doc|xls)(\?|$)|"
    r"mailto:|tel:|javascript:|^#|/login|/signup|/register|/logout|"
    r"/search\?|/share\?",
    re.I
)

# ========================= SCHEMA =========================

EMPTY_RECORD = {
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
}

SCHEMA_DESC = """
Fields:
- title:          max 8 words, user-facing headline
- merchant_name:  name of the merchant/brand offering the benefit
- benefit_type:   ONE of: discount | cashback | points | miles | lounge_access |
                          complimentary | insurance | fee_waiver | installment | other
- category:       ONE of: flights | hotels | food | fuel | fashion | others
- value:          short punchy line like "25% off" or "0% for 12 months"
- location:       user-readable ("Dubai", "UAE", or multiple cities)
- description:    1-2 specific user-facing sentences.
                  BAD: "Get discount at hotels."
                  GOOD: "Get 25% off at Jumeirah Hotels when booking direct with Visa."
- terms:          user-facing T&C (min spend, validity, exclusions). "" if none on page.
- source_url:     URL of page extracted from
- benefit_url:    direct redeem link OR same as source_url
- image_url:      hero/deal image URL (skip logos)
- needs_geocoding: true if specific outlet address, false if online/chain-wide
- is_chain:       true if merchant has many locations
- benefit_latitude/longitude: 0 unless page specifies coordinates
"""

# ========================= xAI CLIENT =========================

_xai_client = None
_llm_stats = {"router_calls": 0, "extractor_calls": 0,
              "in_tokens": 0, "out_tokens": 0}

def xai():
    global _xai_client
    if _xai_client is None:
        api_key = os.environ.get("XAI_API_KEY")
        if not api_key:
            raise RuntimeError("Set XAI_API_KEY environment variable")
        _xai_client = OpenAI(
            api_key=api_key,
            base_url=CONFIG["xai_base_url"],
        )
    return _xai_client

def llm_call(model, system, user, max_tokens=2000):
    """Single xAI call via OpenAI-compatible API. Returns text + tracks usage."""
    resp = xai().chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
    )
    # Track usage
    if resp.usage:
        _llm_stats["in_tokens"]  += resp.usage.prompt_tokens or 0
        _llm_stats["out_tokens"] += resp.usage.completion_tokens or 0
    return resp.choices[0].message.content or ""

def parse_json(text):
    """Extract JSON from LLM output (handles code fences)."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    # Seek to first { or [
    for i, c in enumerate(text):
        if c in "{[":
            text = text[i:]
            break
    # Try to trim trailing garbage after the last closing brace/bracket
    last = max(text.rfind("]"), text.rfind("}"))
    if last > 0:
        text = text[:last + 1]
    return json.loads(text)

# ========================= LLM: URL ROUTER =========================

ROUTER_SYSTEM = """You are a URL router for a web crawler. Given a user's query
and a list of candidate URLs (with their anchor text), decide which ones are
worth visiting to satisfy the query.

Return ONLY a JSON array of URLs to KEEP. No explanation, no code fences.

DEFAULT BEHAVIOR: KEEP.
The cost of visiting a page is tiny; the cost of missing a real offer is high.
Only reject when you have STRONG evidence the page cannot contain relevant
information. When in doubt, always keep.

KEEP the URL if ANY of these are true:
- Anchor text or URL path contains deal/offer/promo/discount/cashback/reward/
  voucher/coupon/benefit/perk/bonus/partner/lounge/dining/wellness/travel.
- Anchor text looks like a merchant, brand, venue, restaurant, hotel, airline,
  retailer, or partner name — EVEN WITH NO OFFER KEYWORD. Example: "The Daily
  Al Marjan Island", "Jumeirah Hotels", "Careem", "Emirates". These are almost
  always detail pages for an individual benefit.
- Anchor text is a category tile like "Dine", "Travel", "Shop", "Relax",
  "Lifestyle", "Fitness", "Entertainment" — these lead to offer listings.
- The URL contains /partner, /merchant, /venue, /category, /card, /product, a
  slug like /the-daily-al-marjan-island, or a numeric ID.
- Anchor text is short/empty but the URL path looks like a detail page
  (multiple slug segments, not just /help or /about).
- You are simply unsure.

REJECT ONLY if the URL clearly leads to:
- Legal/compliance (privacy, terms, cookies, disclaimer, regulatory)
- Company info (about-us, our-story, leadership, investor, csr)
- Careers/jobs/hiring
- Press/news/blog/media-center (unless the query is about news)
- Help center, support, faq, contact-us, customer service, complaints
- Auth pages (login, signup, register, logout, forgot-password)
- Sitemap, rss/feed, language/region switchers
- Social media profiles (facebook.com, instagram.com, twitter.com, etc.)
- App store links (apps.apple.com, play.google.com)

Examples:

Query: "find credit card deals and offers"
Input: [
  {"url": "https://site.com/deals/amazon",           "text": "Amazon - 10% off"},
  {"url": "https://site.com/careers",                "text": "Jobs"},
  {"url": "https://site.com/partners/jumeirah",      "text": "Jumeirah Hotels"},
  {"url": "https://site.com/dine/the-daily-marjan",  "text": "The Daily Al Marjan Island"},
  {"url": "https://site.com/category/travel",        "text": "Travel"},
  {"url": "https://site.com/about-us",               "text": "About Us"},
  {"url": "https://site.com/offers/vegetarian-room", "text": "Vegetarian Room by Address"},
  {"url": "https://site.com/privacy",                "text": "Privacy Policy"},
  {"url": "https://site.com/card/platinum",          "text": "Platinum Card"}
]
Output: [
  "https://site.com/deals/amazon",
  "https://site.com/partners/jumeirah",
  "https://site.com/dine/the-daily-marjan",
  "https://site.com/category/travel",
  "https://site.com/offers/vegetarian-room",
  "https://site.com/card/platinum"
]

Notice: bare venue names ("The Daily Al Marjan Island", "Vegetarian Room by
Address"), category tiles ("Travel"), and product pages ("Platinum Card") are
ALL kept even without explicit offer keywords."""

async def llm_filter_urls(query, url_items, log_fn):
    """Batch-route URLs through the router model."""
    keep = set()
    bs = CONFIG["router_batch_size"]

    for i in range(0, len(url_items), bs):
        batch = url_items[i:i + bs]
        prompt = f"""Query: {query}

Candidate URLs:
{json.dumps(batch, ensure_ascii=False, indent=2)}

Return a JSON array of URLs to keep (visit). Be inclusive.
"""
        try:
            resp = await asyncio.to_thread(
                llm_call, CONFIG["router_model"], ROUTER_SYSTEM, prompt, 2000
            )
            _llm_stats["router_calls"] += 1
            kept = parse_json(resp)
            if isinstance(kept, list):
                for u in kept:
                    if isinstance(u, str):
                        keep.add(u)
            log_fn(f"  router batch {i//bs+1}: kept {len(kept)}/{len(batch)}")
        except Exception as e:
            log_fn(f"  ⚠ router error on batch {i//bs+1}: {e} (keeping all as fallback)")
            for it in batch:
                keep.add(it["url"])

    return keep

# ========================= LLM: SCHEMA EXTRACTOR =========================

EXTRACTOR_SYSTEM = f"""You extract structured data from a web page.
Given the page's cleaned content, fill this schema as accurately as possible.

{SCHEMA_DESC}

Rules:
- Only use information actually on the page. Do NOT invent or hallucinate.
- Leave fields as "" (empty string) or 0 (for numbers) if not found.
- For benefit_type and category, choose the SINGLE best-fit enum value.
- Keep title under 8 words.
- Description must be SPECIFIC — include what, where, how much. Not generic.
- Return ONLY the JSON object, no explanation, no code fences."""

def extract_with_llm(url, snapshot, log_fn):
    """Run extraction on one page. Returns filled schema dict."""
    prompt = f"""URL: {url}

Page title: {snapshot.get('title', '')}

Main text:
{snapshot.get('text', '')[:6000]}

Headings:
{json.dumps(snapshot.get('headings', [])[:20], ensure_ascii=False)}

Candidate images:
{json.dumps(snapshot.get('images', [])[:5], ensure_ascii=False)}

Candidate CTA/benefit links:
{json.dumps(snapshot.get('cta_links', [])[:5], ensure_ascii=False)}

Extract the schema. Fill what's on the page, leave rest blank.
"""
    try:
        resp = llm_call(CONFIG["extractor_model"], EXTRACTOR_SYSTEM, prompt, 1500)
        _llm_stats["extractor_calls"] += 1
        data = parse_json(resp)
        rec = dict(EMPTY_RECORD)
        rec.update({k: v for k, v in data.items() if k in EMPTY_RECORD})
        rec["source_url"] = url
        if not rec.get("benefit_url"):
            rec["benefit_url"] = url
        return rec
    except Exception as e:
        log_fn(f"  ⚠ extraction failed for {url}: {e}")
        rec = dict(EMPTY_RECORD)
        rec["source_url"] = url
        rec["benefit_url"] = url
        return rec

# ========================= HELPERS =========================

def norm_url(url):
    try:
        p = urlparse(url)
        return urlunparse((p.scheme, p.netloc,
                           p.path.rstrip("/") or "/", "", p.query, ""))
    except:
        return url

def clean_text(s):
    return re.sub(r"\s+", " ", (s or "")).strip()

def same_domain(url, base):
    try:
        n = urlparse(url).netloc.lower()
        return n == base or n.endswith("." + base)
    except:
        return False

# Regex fast-path
KEEP_PAT = re.compile(
    r"/(deal|offer|promo|perk|benefit|discount|cashback|reward|coupon|"
    r"view-deal|voucher|bonus)[s]?(/|\?|$)",
    re.I
)
SKIP_PAT = re.compile(
    r"/(about|career|job|contact|privacy|terms|legal|sitemap|"
    r"press|news|blog|author|tag/|feed|rss|help|support|faq)(/|\?|$)",
    re.I
)

def fast_classify(url):
    if SKIP.search(url):     return "skip"
    if KEEP_PAT.search(url): return "keep"
    if SKIP_PAT.search(url): return "skip"
    return "ambiguous"

# ========================= LOGGING =========================

_log_fp = None
def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _log_fp:
        _log_fp.write(line + "\n")
        _log_fp.flush()

# ========================= PAGE INTERACTION =========================

async def expand_page(page):
    ph, stale = 0, 0
    for _ in range(CONFIG["scroll_rounds"]):
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except:
            break
        await page.wait_for_timeout(600)
        for sel in ["button:has-text('Load')", "button:has-text('More')",
                    "button:has-text('Show')", "[class*='load-more']"]:
            try:
                for btn in await page.query_selector_all(sel):
                    try:
                        if await btn.is_visible():
                            await btn.click(timeout=1500)
                            await page.wait_for_timeout(500)
                    except:
                        pass
            except:
                pass
        try:
            h = await page.evaluate("document.body.scrollHeight")
        except:
            break
        if h == ph:
            stale += 1
            if stale >= 2:
                break
        else:
            stale = 0
        ph = h

def find_next_page(soup, url):
    for tag in soup.find_all(["a", "link"], rel=True):
        r = tag.get("rel", [])
        if isinstance(r, list) and "next" in r and tag.get("href"):
            return urljoin(url, tag["href"])
    for a in soup.find_all("a", href=True):
        cls = " ".join(a.get("class") or []).lower()
        if "next" in cls and "prev" not in cls:
            return urljoin(url, a["href"])
    for a in soup.find_all("a", href=True):
        t = a.get_text(strip=True).lower()
        if t in {"next", "›", "»", "→", "next page"}:
            return urljoin(url, a["href"])
    qs = parse_qs(urlparse(url).query)
    for k in ("page", "p", "pg", "offset"):
        if k in qs:
            try:
                n = int(qs[k][0]) + 1
                nq = {x: y[:] for x, y in qs.items()}
                nq[k] = [str(n)]
                return urlunparse(urlparse(url)._replace(query=urlencode(nq, doseq=True)))
            except:
                pass
    return None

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

def build_page_snapshot(soup, url):
    title = clean_text(soup.title.get_text()) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
        tag.decompose()

    headings = []
    for lvl in ("h1", "h2", "h3"):
        for h in soup.find_all(lvl)[:10]:
            t = clean_text(h.get_text())
            if t and len(t) < 300:
                headings.append({"level": lvl, "text": t})

    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = clean_text(main.get_text(separator=" ")) if main else ""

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
        if len(images) >= 10:
            break

    cta = []
    CTA_TEXTS = {"shop now", "redeem", "book now", "buy now", "visit website",
                 "apply now", "get offer", "claim", "order now", "avail"}
    for a in soup.find_all("a", href=True):
        t = clean_text(a.get_text()).lower()
        if t in CTA_TEXTS:
            full = urljoin(url, a["href"])
            if not SKIP.search(full):
                cta.append({"url": full, "text": t})
        if len(cta) >= 10:
            break

    return {"title": title, "text": text[:8000], "headings": headings,
            "images": images, "cta_links": cta}

# ========================= STAGE 1: CRAWL =========================

class URLCollector:
    def __init__(self, start_url):
        self.start = start_url
        self.domain = urlparse(start_url).netloc.lower()
        self.visited = set()
        self.vlock = asyncio.Lock()
        self.queue = asyncio.Queue()
        self.discovered = []
        self.dlock = asyncio.Lock()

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

    async def add_discovered(self, item):
        async with self.dlock:
            self.discovered.append(item)

    def _looks_like_listing(self, url, text):
        low = url.lower()
        t = (text or "").lower()
        if any(k in low for k in ["/category/", "/categories/", "/deals/",
                                   "/offers/", "/section/", "/browse/"]):
            return True
        if re.search(r"[?&](page|p|offset)=\d+", low):
            return True
        if re.search(r"/page/\d+", low):
            return True
        if text and len(text) < 25 and not any(
            skip in t for skip in ["read more", "view", "click"]):
            return True
        return False

    async def worker(self, wid, page):
        while True:
            async with self.vlock:
                if len(self.visited) >= CONFIG["max_pages"]:
                    break
            try:
                url = await asyncio.wait_for(self.queue.get(), timeout=8.0)
            except asyncio.TimeoutError:
                break
            if not await self.try_visit(url):
                self.queue.task_done()
                continue

            log(f"[T{wid}][{len(self.visited)}] {url[:90]}")
            try:
                await page.goto(url, wait_until="domcontentloaded",
                                timeout=CONFIG["page_timeout"])
                try:
                    await page.wait_for_load_state("networkidle",
                                                   timeout=CONFIG["idle_timeout"])
                except PWTimeout:
                    pass
                await expand_page(page)
                html = await page.content()
            except Exception as e:
                log(f"[T{wid}] ✗ {e}")
                self.queue.task_done()
                continue

            soup = BeautifulSoup(html, "html.parser")

            for item in extract_links_with_context(soup, url):
                if not self.ok(item["url"]):
                    continue
                if len(self.discovered) >= CONFIG["max_url_list"]:
                    break
                item["found_on"] = url
                await self.add_discovered(item)

                if self._looks_like_listing(item["url"], item["text"]):
                    async with self.vlock:
                        if norm_url(item["url"]) not in self.visited:
                            await self.queue.put(item["url"])

            nxt = find_next_page(soup, url)
            if nxt and self.ok(nxt):
                async with self.vlock:
                    if norm_url(nxt) not in self.visited:
                        await self.queue.put(nxt)

            self.queue.task_done()
            await page.wait_for_timeout(CONFIG["delay_ms"])

    async def run(self):
        await self.queue.put(self.start)
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=CONFIG["headless"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent=CONFIG["user_agent"],
                viewport={"width": 1366, "height": 900},
            )
            tabs = [await ctx.new_page() for _ in range(CONFIG["parallel_tabs"])]
            workers = [asyncio.create_task(self.worker(i, tabs[i]))
                       for i in range(CONFIG["parallel_tabs"])]
            await asyncio.gather(*workers)
            await browser.close()

        seen = set()
        unique = []
        for item in self.discovered:
            n = norm_url(item["url"])
            if n not in seen:
                seen.add(n)
                unique.append(item)
        return unique

# ========================= STAGE 2: HYDRATE =========================

class Hydrator:
    def __init__(self, urls):
        self.urls = urls
        self.queue = asyncio.Queue()
        self.rlock = asyncio.Lock()
        self.count = 0
        self._first = True
        with open(CONFIG["output_file"], "w") as f:
            f.write("[\n")

    async def append_record(self, rec):
        async with self.rlock:
            with open(CONFIG["output_file"], "a", encoding="utf-8") as f:
                if not self._first:
                    f.write(",\n")
                json.dump(rec, f, ensure_ascii=False, indent=2)
                self._first = False
            self.count += 1
            if self.count % 10 == 0:
                log(f"  💾 {self.count} records saved")

    async def worker(self, wid, page):
        while True:
            try:
                url = await asyncio.wait_for(self.queue.get(), timeout=5.0)
            except asyncio.TimeoutError:
                break

            log(f"[H{wid}][{self.count+1}] {url[:90]}")
            try:
                await page.goto(url, wait_until="domcontentloaded",
                                timeout=CONFIG["page_timeout"])
                try:
                    await page.wait_for_load_state("networkidle",
                                                   timeout=CONFIG["idle_timeout"])
                except PWTimeout:
                    pass
                html = await page.content()
                soup = BeautifulSoup(html, "html.parser")
                snap = build_page_snapshot(soup, url)
                rec = await asyncio.to_thread(extract_with_llm, url, snap, log)
                await self.append_record(rec)
            except Exception as e:
                log(f"[H{wid}] ✗ {e}")
                rec = dict(EMPTY_RECORD)
                rec["source_url"] = url
                rec["benefit_url"] = url
                await self.append_record(rec)
            finally:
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
            tabs = [await ctx.new_page() for _ in range(CONFIG["parallel_tabs"])]
            workers = [asyncio.create_task(self.worker(i, tabs[i]))
                       for i in range(CONFIG["parallel_tabs"])]
            await asyncio.gather(*workers)
            await browser.close()

        with open(CONFIG["output_file"], "a") as f:
            f.write("\n]\n")

# ========================= MAIN =========================

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="Start URL")
    ap.add_argument("--query", required=True, help="What you're looking for")
    ap.add_argument("--skip-crawl", action="store_true")
    ap.add_argument("--skip-hydrate", action="store_true")
    args = ap.parse_args()

    if not os.environ.get("XAI_API_KEY"):
        print("ERROR: set XAI_API_KEY")
        print("  Get a key at https://x.ai → Console → API Keys")
        sys.exit(1)

    global _log_fp
    _log_fp = open(CONFIG["log_file"], "w", encoding="utf-8")
    t0 = time.time()

    # Verify xAI connectivity up front
    try:
        test = xai().chat.completions.create(
            model=CONFIG["router_model"],
            max_tokens=10,
            messages=[{"role": "user", "content": "ping"}],
        )
        log(f"✓ xAI API reachable ({CONFIG['router_model']})")
    except Exception as e:
        log(f"✗ xAI connection failed: {e}")
        sys.exit(1)

    # --- STAGE 1 ---
    if not args.skip_crawl:
        log(f"\n{'='*60}")
        log(f"STAGE 1: CRAWL & COLLECT URLS")
        log(f"{'='*60}")
        log(f"Start: {args.url}")
        log(f"Query: {args.query}")
        log(f"Router: {CONFIG['router_model']}")

        collector = URLCollector(args.url)
        discovered = await collector.run()
        log(f"Discovered {len(discovered)} unique URLs")

        auto_keep, ambiguous, auto_skip = [], [], 0
        for item in discovered:
            c = fast_classify(item["url"])
            if c == "keep":    auto_keep.append(item)
            elif c == "skip":  auto_skip += 1
            else:              ambiguous.append(item)
        log(f"Regex auto-keep: {len(auto_keep)}")
        log(f"Regex auto-skip: {auto_skip}")
        log(f"Ambiguous (LLM): {len(ambiguous)}")

        llm_kept = set()
        if ambiguous:
            log(f"Running Grok router on {len(ambiguous)} URLs...")
            llm_kept = await llm_filter_urls(args.query, ambiguous, log)
            log(f"LLM kept: {len(llm_kept)}")

        final = [it["url"] for it in auto_keep] + list(llm_kept)
        final = list(dict.fromkeys(norm_url(u) for u in final))

        Path(CONFIG["urls_file"]).write_text(
            json.dumps(final, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"✓ Stage 1 done. {len(final)} URLs → {CONFIG['urls_file']}")
    else:
        final = json.loads(Path(CONFIG["urls_file"]).read_text())
        log(f"Loaded {len(final)} URLs from {CONFIG['urls_file']}")

    # --- STAGE 2 ---
    if not args.skip_hydrate and final:
        log(f"\n{'='*60}")
        log(f"STAGE 2: HYDRATE (Grok extraction)")
        log(f"{'='*60}")
        log(f"URLs: {len(final)}")
        log(f"Extractor: {CONFIG['extractor_model']}")

        hyd = Hydrator(final)
        await hyd.run()
        log(f"✓ Stage 2 done. {hyd.count} records → {CONFIG['output_file']}")

    # --- SUMMARY ---
    el = time.time() - t0
    # xAI pricing as of 2026:
    # Router (grok-4-1-fast): $0.20/M in, $0.50/M out
    # Extractor (grok-4):     $3.00/M in, $15.00/M out
    # Approximate split: router calls use small prompts, extractor uses larger
    # We don't separate token usage by model here; rough est. assumes bulk is extractor.
    cost_hi = (_llm_stats["in_tokens"] * 3.0 + _llm_stats["out_tokens"] * 15.0) / 1_000_000
    cost_lo = (_llm_stats["in_tokens"] * 0.2 + _llm_stats["out_tokens"] * 0.5) / 1_000_000
    log(f"\n{'='*60}")
    log(f"SUMMARY")
    log(f"{'='*60}")
    log(f"Total time:       {el:.0f}s ({el/60:.1f} min)")
    log(f"Router calls:     {_llm_stats['router_calls']}")
    log(f"Extractor calls:  {_llm_stats['extractor_calls']}")
    log(f"Input tokens:     {_llm_stats['in_tokens']:,}")
    log(f"Output tokens:    {_llm_stats['out_tokens']:,}")
    log(f"Est. cost range:  ${cost_lo:.2f} – ${cost_hi:.2f}")
    _log_fp.close()

if __name__ == "__main__":
    asyncio.run(main())