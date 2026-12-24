---
name: known-issues
description: Use before changing crawler or API behaviour, when fixing a bug, reviewing a change, estimating risk, or when records are missing, wrong, duplicated or a job is slow or costly. Holds the audited list of open defects with evidence, locations and fixes.
---

# Known issues (audit)

Audited at commit `b63acad` on 2026-12-18: every tracked source file read in full, every cited line anchor re-checked against the file, and the
behaviours below run as probes. Status is OPEN unless marked FIXED (date, commit).

Evidence labels: **Reproduced** = a probe I ran showed it. **By code** = traced from the source and not executed; treat as unproven. Probes used a
stubbed `llm_call`/`run_scrape`, a local HTTP server on 127.0.0.1 and a headless Chromium (playwright's `chromium-1243` build); no real site, real LLM or
Serper call was made, and no live scrape was run. Anything that depends on real sites or real model output is marked **not verified**.
Line numbers are anchors: re-grep before relying on them. When you fix an item, mark it FIXED here; when you find a new one, add it with a label.

## High

**1. No URL validation or auth; `file://` and internal seeds are accepted and crawled. Reproduced.** `api.py:60` `url: str` is unvalidated and no
route has auth.
- With a stubbed scraper, `POST /scrape/jobs` returned 202 for `file:///etc/passwd`, `http://169.254.169.254/latest/meta-data/` and
  `http://localhost:8000/healthz`; `GET /scrape/jobs` returned 200 with no credentials; `DELETE` is equally open.
- `URLCollector.ok()` returned True for a `file://` seed and for the metadata-IP seed (for `file://` the seed domain is `''`, which equals itself).
- In headless Chromium, after the `goto` the workers perform, `paginate_and_collect_html` captured a local `file://` page and
  `build_page_snapshot(...)["text"]` contained its text, which is the field sent to the LLM.
- Not verified: a fetch of the real metadata endpoint (no cloud host here); the LLM call and the response leg (stubbed).
- Fix: allow only http/https; resolve the host and reject private, loopback, link-local and metadata ranges (recheck after redirects); require an
  API key or keep the service on an internal network.

**2. FIXED (2026-12-23, this branch) for single-card requests. Other-card records were stamped with this request's `card_id`. Reproduced (stubbed `llm_call`).** `run_scrape` now defaults `card_filter` to the one card; probe: seed `Platinum` with the model returning Gold, Platinum, no-card and Gold-exclusive deals gave only Platinum and the no-card deal. Multi-card seeds are unchanged. Original finding: `scrap.py:641-651` (`_clean_and_fanout`) drops
explicit other-card records only when `card_filter` is set; `_hydrate_one` (`scrap.py:2951`) ignores `card_name` and stamps the request `card_id`;
the API exposes `card_name` and `card_filter` as separate optional fields (`api.py:65-66`). Probe: seed card `Platinum`, no `card_filter`, model returns
`Gold`, `Platinum` and empty-card records: all three came out hydrated with `card_id=card-1`. With `card_filter="Platinum"` the Gold record was dropped.
Fix: in the API default `card_filter = card_name` when empty, or drop records whose non-empty `card_name` does not match the request card.

**3. FIXED (2026-12-23, this branch) Silent loss of offers on large pages. Reproduced.** Was: text cut to 50,000 chars and a truncated JSON reply returned `[]`
with no retry. Now `extract_with_llm` chunks the text and halves a failing chunk (see `extraction-card-attribution`). Probe with a stubbed LLM: a 449,000-char
page with 5,000 offers gave 5,000/5,000 unique records in 10 calls; with the stub failing any call over 400 offers, still 5,000/5,000 in 28 calls. Remaining:
pages over `extract_max_chunks` x 50,000 chars still lose the tail (logged); the Load-More page expanded into one snapshot is unchanged; not verified against
a real model or a real large page.

**4. No budget, deadline or concurrency limit. By code.**
- Caps from `CONFIG`: `max_pagination_pages` 1000 (`:143`), `max_numbered_sweep` 1000 (`:151`), `max_filter_chips` 60 (`:150`, a separate count in each of the
  chip and checkbox enumerators, `:2047` and `:2144`), `max_url_list` 5000 (`:170`), `max_pages` 1500 (`:134`). There is no wall-clock timeout and no token or cost
  ceiling; the cost estimate is computed after the run with hard-coded prices (`:2889-2890`).
- Each job starts its own Chromium with 12 tabs: one per Stage 1 iteration that has queued URLs, plus one in Stage 2. Only LLM calls share a semaphore
  (`:95-102`). `docker-compose.yml` sets a 4G memory limit and a 2G `/tmp` tmpfs and its comment sizes 12 tabs for one job.
- Not verified: that tmpfs usage counts against the container memory limit (Docker behaviour, not tested here); real memory use per job.
- Fix: a per-job deadline and max-LLM-calls/snapshots budget in `run_scrape`; a job-level semaphore (1-2 concurrent browsers); TTL cleanup of finished jobs.

## Medium

**5. DELETE on a running job resurrects state. Reproduced.** `api.py:444-455` pops the task, cancels it and removes the dir. The cancelled `_run_job` then
runs its `CancelledError` handler (`:274-281`), whose `_write_state` does `mkdir(parents=True)` and writes `failed`. Observed: dir absent right after
DELETE, present 0.5 s later with status `failed`; three such dirs were left in the temp dir by my own probes. Fix: skip the write when the job was
deleted, or write only if the dir still exists.

**6. `headless` and `max_pagination` are no-ops. Reproduced.** `run_scrape` (`scrap.py:2757`) accepts both and never uses them (a grep shows the only
uses of `headless` and `max_pagination_pages` read `CONFIG`); the former `pass` stubs for `max_pagination` in `api.py` and `scrap.py` were removed 2026-12-23. A stubbed run received `headless=True`. Do not fix by
mutating global `CONFIG` per job.

**7. FIXED (2026-12-24, branch `scraper-field-quality`): the key now has the numbers from description and terms, both dates and `benefit_type`. Offers differing only in wording still merge; reworded duplicates are still kept.** Original: FIXED (2026-12-24) for location and end date (now in the key); offers differing only in terms still merge. Dedup collapses distinct offers. Reproduced.** `record_hash` (`:745`) is card|merchant|title|value. Same merchant, title and value with different
location and terms (Dubai Mon-Thu vs Abu Dhabi Fri-Sun) produced an identical hash, so the second is dropped. Fix: include location and a
terms/description digest.

**8. FIXED (2026-12-23, this branch) A `www.` seed rejected its own site and sibling subdomains. Reproduced.** `same_domain` now compares `site_root()` (registrable-style root,
three labels for `x.com.ae` style), so `www.emiratesnbd.com` accepts `lifestyle.emiratesnbd.com`; `evil.com/emiratesnbd.com` and `notemiratesnbd.com` are still rejected (probe).

**9. FIXED (2026-12-23, this branch) Offset-style paging advanced by 1. Reproduced (real browser).** `start`, `offset` and `from` were removed from `PAGE_PARAM_KEYS`; they are item offsets, not page numbers.

**22. FIXED (2026-12-23, this branch) Popup windows piled up and filter sweeps were sequential and slow. Reproduced (real browser, lifestyle.emiratesnbd.com/en/deals).** The "+" clicks opened ~18 card-page windows per expansion; 146-173 were open after a sweep and re-navigations timed out at 25 s. Fixed by `_guard_context`/`_new_tab`; chips now run in parallel tabs. Probes: synthetic site 25.4 s sequential vs 14.5 s with 3 tabs, identical 27 offers, no leaked tabs, survives clicks that raise and a tiny budget; ENBD deals page 274 s -> 102 s with the same 427 unique text lines. Not verified: every ENBD chip (only 3 of 17 views were new content, the rest were judged redundant or stopped by the 3-in-a-row rule, which could end a group early).

**23. FIXED (2026-12-23, this branch) `structural_fingerprint` hashes only the first 300 chunks. Reproduced (pure function).** `chunks[:300]` in `scrap.py`: two 400-item lists differing only
after item 350 hash the same, so paging, load-more and filter clicks that change only the tail of a long list read as "nothing changed".

**24. FIXED (2026-12-23, this branch) `_is_novel` drops views with a few new offers. Reproduced (pure function).** A view with 2 unseen offers among 29 lines is below `min_new` 0.10 and discarded.
Site chrome lines also counted in the denominator. Now all chunks are hashed, and a view is dropped only when it has no new line outside script/nav/header/footer.

**25. FIXED (2026-12-24, this branch) Client-rendered lists were captured too early. Reproduced (adcb.com/offers).** Three causes: expansion started before the app drew;
filter discovery ran on the tab left by the paging guess (`?page=2`); a pager highlight counted as new content while the list request was in flight (page 2 held page 1's
offers). Seed runs gave 1 to 213 offer lines; after `_wait_rendered`, returning to the start URL and `_Requests`, all pages in 2 of 2 runs. Open: Mashreq offer-line count varies
between runs (36 to 46, cause not traced); a filtered view whose first page is already known is not paged.

**10. FIXED (2026-12-23, this branch) Stage 2 reloaded and re-expanded pages Stage 1 had just expanded. Reproduced.** Cause: Stage 1 needs links, Stage 2 needs
snapshots, and nothing was shared, so every extract URL Stage 1 visited (the seed and BOTH pages) went through the browser and `paginate_and_collect_html` twice.
Now Stage 1 keeps their snapshots and API bucket and the Hydrator reuses them. Probe (local site, real Chromium, stubbed LLM): `/offers` loads 2 -> 1,
identical records before and after. Second probe (Load-more button, `rel=next` paging, three detail pages): the same 18 records old and new, extractor calls 9 and 9,
listings loaded 2 -> 1 (`/offers?page=2` 4 -> 2), 38.0 s -> 35.6 s. Remaining: LEAF-only pages are still visited once in Stage 2 only (correct); `paginate_and_collect_html` still probes `?page=2`
on every page, including detail pages (seen as `/o/N?page=2` hits).

**11. Router edge cases. Partly reproduced.**
- Reproduced: `llm_classify_urls` keeps a key the model invented (`https://x.com/INVENTED` came back as `LEAF` alongside the real URLs); on an LLM error every
  URL in the batch is `BOTH`.
- By code: `stage1_crawl_and_classify` iterates all of `new_class` (`:2563-2571`), so an invented `LEAF`/`BOTH` key is added to the extract set and later
  navigated; `seed_pairs = next_seeds[:50]` (`:2578`) drops further branches silently; batches run sequentially (`:376`).
- Fix: ignore keys not in the batch; log truncation; batch concurrently.

**12. FIXED (2026-12-23, commit 5c753e3) Serper image blocklist false positives. Reproduced.** The blocklist and Serper image lookup were removed; original finding: `serper.py:88` uses `host.endswith(bad)` with no dot boundary, so `netflix.com`, `fedex.com`,
`dropbox.com`, `wix.com` and `premedium.com` returned blocked (via the entries `x.com` and `medium.com`). Fix: drop the bare `endswith(bad)` clause and keep
`host == bad or host.endswith("." + bad)`.

**13. FIXED (2026-12-24, branch `scraper-field-quality`): exact host label match.** Original: Serper self-referential skip too loose. Reproduced.** `_is_self_referential` (`serper.py:54-73`) uses substring in either direction: merchant `Emirates`
on `emiratesnbd.com`, `Noon` on `noonbank.com` and `Etihad` on `etihadcard.com` returned True (skipped, so no geo or image). Fix: require normalized
equality or a whole-word match.

**14. Serper failures are invisible and counted as calls. Reproduced.** `places_lookup` returns `None` on any exception (`serper.py:140`).
Probe (before the image removal): with every request raising a 401, `enrich_records` logged only `geo: 0/3 (API: 1, cache hit: 2) · image: 0/3 (API: 1, cache hit: 2)`; no
failure was logged and the failed call counted as an API call. By code: the `None` is cached for that merchant for the rest of the job. Fix: count and log
non-200s; stop after repeated auth or quota errors.

**15. Click strategies can navigate the tab away; paging leaves the tab on a different URL. Reproduced (real browser).** FIXED (2026-12-24) for load-more buttons: a click that changes the path goes back and that label is not clicked again (local page: 0 of 6 offers before, 6 of 6 after). Accordion and paging cases below are still open.
- Load-more selectors include `button:has-text('More')` (`:882`); accordion selectors include `[aria-expanded='false']`, `button:has-text('Terms')` and `summary`
  (`:859-875`). Only the JS "+" path checks for navigation and goes back (`:1317-1327`). Probe: a page whose `More` button runs `location.href='/other'`: after
  `expand_initial` the tab URL was `/other` and the captured HTML was the other page, which the caller would record under the original URL.
- Probe: a server that returns identical content for every `?page=N`: `paginate_and_collect_html` returned 1 snapshot and left the tab on `...?page=2`.
  By code, the click-paging and fingerprint-sweep steps then run against that tab with `start_url` bookkeeping (`:2277-2290`); the filter enumerators
  re-navigate to `start_url` themselves.
- Fix: compare `page.url` after each click pass; restrict `aria-expanded` to non-nav containers; renavigate to `start_url` between strategies.

**16. Tests. Reproduced.** See `testing`. FIXED (2026-12-24): T2 failed with `KeyError: 'card_id'` (stale stub) and stopped T3 from running. Still open:
pytest is missing; nothing covers the logic where most of these bugs live.

**17. `output.json` is invalid JSON until the run completes. Reproduced (init state).** `Hydrator.__init__` writes `[` (`:2615`); the closing `]` is written
only after `run()` finishes (`:2731`). Probe: right after construction the file is `'[\n'` and `json.loads` raises. By code, a crash or cancel mid-run leaves it that
way, and a `--skip-crawl` rerun truncates the file at construction. Fix: JSONL, or write a temp file and rename on completion.

**26. FIXED (2026-12-24, branch `perf-faster-paging`) "All cards" labels were dropped by the card filter. Reproduced (pure function).** `_card_matches_filter("All ADCB credit cards", "ADCB TouchPoints Platinum")` returned False. Open: still False when the request name lacks the bank, and for network labels (`All Visa cards`). Whether the real model returns such labels is not verified.

**27. FIXED (2026-12-24, branch `perf-faster-paging`) "Next" clicked a page number and skipped pages. Reproduced (adcb.com/offers, Dining).** `[class*='pagination'] [class*='next']` matched `ant-pagination-item-before-jump-next`, so the first click went from page 1 to 3; the numbered sweep recovered page 2 at the cost of re-walking all 77 pages. After the fix pages 1-6 came in order.

**28. FIXED (2026-12-24, branch `perf-generic-speedup`) Offers never reached the LLM on some layouts. Reproduced (pure function).** `build_page_snapshot` took the first `<article>` when there was no `<main>`, and removed every `header`/`footer`/`aside`: synthetic pages lost 2 of 3 or 3 of 3 offers. First pages of six bank seeds (DIB timed out) had no missing offer lines with either version.

**29. FIXED (2026-12-24, branch `scraper-field-quality`) Wrong pins, generic location, wrong category, unparsed dates. Reproduced (pure functions,
stubbed LLM/Places, replay of old Places candidates).** First Places hit was taken unchecked; the prompt asked for "Dubai"/"UAE"; category had no
definitions; "31st December 2026" parsed to 0. Open: live-model accuracy not verified; `api_data` cut to 6,000 chars may lose coordinates; chains
with no branch named get no pin; consumer-side problems in `bnfits-integration`.

**30. FIXED (2026-12-24, branch `scraper-field-quality`) Offers missed or a page returned empty, at random. Reproduced (real model, saved
pages).** See `extraction-card-attribution`. Still not guaranteed: one run in ten found 10 of 12. Router and other model calls are just as
variable and were not measured.

**31. FIXED (2026-12-24, branch `card-filter-everyone`) Card filter dropped an offer for everyone. Reproduced (real model, synthetic page).** The
filter block in `_extract_once` only named offers universal to "all of this issuer's cards", so "Offers for everyone: 10% off at Costa Coffee" was
left out: kept in 9 of 16 runs on the old prompt, 16 of 16 on the new one. The new wording also covers all-customer and network-wide (Visa,
Mastercard) offers; another card's, Business Banking and co-brand-only offers were excluded in all 16. The "all Visa cards" offer was kept in 13 of
16 new runs (2 old-wording iterations included), so it is still not guaranteed. Not verified on a real site.

## Low

18. FIXED (2026-12-23): `validate.py` deleted (dead: not imported, not in Dockerfile or compose).
19. The loyalty prompt says `merchant    = the venue/partner` (`scrap.py:542`) but the schema field is `merchant_name`. By code, a `merchant` key is dropped by
    the `EMPTY_RECORD` allow-list and `_derive_merchant` falls back to the title. Not verified against a real model.
20. `SKIP` regex (`:186`): `.docx` is not skipped while `.doc` is; `/registered-merchants` and `/login-offers` are skipped; the `^#` alternative returned
    False on `https://x.com/#a` (all reproduced).
21. Hygiene (each checked in the files): tracebacks are returned to clients (`api.py:288`, `:365-370`); the Dockerfile has no `USER` directive, so the
    container runs as root; `requirements.txt` uses `>=` everywhere; `@app.on_event("startup")` emits FastAPI's deprecation warning on import; dead code
    (`fanned`, the two `max_pagination` `pass` blocks, unused test imports) was removed 2026-12-23; the CLI passes no `hydration_opts`, so it never runs Serper; there
    is no README; `scrap.py` is 3,074 lines with inline browser JS.

## Suggested order

1. Findings 1 and 2 (security, data correctness; small changes). 2. Findings 3 and 4 (silent loss, runaway cost). 3. Findings 5, 6, 8, 12, 13 (small,
contained). 4. Fix the tests (16) and add unit tests for the pure functions, then 7, 9, 10, 11, 15 behind them.
