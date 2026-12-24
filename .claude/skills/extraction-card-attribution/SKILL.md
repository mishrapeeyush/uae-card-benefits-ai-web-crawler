---
name: extraction-card-attribution
description: Use when changing the LLM prompts, SCHEMA_DESC or EMPTY_RECORD, card_name fan-out, card_filter, loyalty program or tier filtering, date parsing, merchant fallback, _hydrate_one field mapping, or when records are missing, duplicated or attached to the wrong card.
---

# Extraction and card attribution (`extract_with_llm`)

## Prompt and parsing

- System prompt `EXTRACTOR_SYSTEM` + `SCHEMA_DESC`. User block: goal, optional card-filter block, optional loyalty block, URL, card-context
  block, page title, page text (one chunk of up to `extract_chunk_chars` 50,000 chars; see below), 30 headings, 20 images, 20 CTA links, up to 5 intercepted API payloads cut to 6,000 chars.
- If the DOM call yields nothing and API data exists, one retry with an API-only prompt (12,000 chars of API data).
- `parse_json` strips code fences and takes the first `{`/`[` to the last `]`/`}`. A reply cut off at `extractor_max_tokens` (32,000) is invalid
  JSON.
- `extract_with_llm` is a wrapper: it splits the snapshot text (`snapshot_text_cap` 500,000 stored) into `extract_chunk_chars` pieces with 500 chars of
  overlap (`_split_text`), at most `extract_max_chunks` (10; the tail beyond is dropped and logged). Each chunk is one `_extract_once` call, which returns
  `None` on any exception or bad JSON; the wrapper then halves that chunk and retries (depth 2, chunks under 4,000 chars are given up and logged).
  API data goes to the first chunk only. Overlap duplicates are removed later by `record_hash`.
- Model for router and extractor: `grok-4-1-fast-reasoning` through the OpenAI client at `https://api.x.ai/v1`.

## Completeness (measured 2026-12-24, real model)

The model answers the same page differently each call, sometimes with `{"records": []}`. On a saved 12-offer page `main` returned 0 to 10 offers
over 10 runs. Now: `build_page_snapshot` keeps one line per block, the prompt asks for `offer_count` then every offer, and `_extract_once` asks
once more when fewer records than counted (or none on text with offer signs) come back, adding only what is new (`_add_missed`). Result on the
same pages: 10-13 of 12, another 12-offer page 12 every time; 33 calls against 30. Re-measure with repeated runs before changing the prompt.
`grok-4-1-fast-reasoning` is served by `grok-4.3`.

## Full crawl and merchant naming (2026-12-24, real model)

Mashreq NEO offers, one card, `max_iterations=1`, `main` against this change: 473 vs 1,232 records, 222 vs 229 merchants, location filled 473 vs
1,124 of them, 1,671 s vs 1,864 s, 540 vs 547 extractor calls. The growth is one record per listed branch (one chain had 148). That run showed
offer pages being named after the bank ("Mashreq") instead of the merchant on their first line, on `main` too, which collapses different
merchants' identical plans. The `merchant_name` instruction now says so: 15 of 15 reads of the three failing pages correct (the crawl was not
rerun after that edit).

## Schema

`EMPTY_RECORD` is the allow-list: any other key in the model's output is dropped silently. A new LLM-visible field goes into both
`SCHEMA_DESC` and `EMPTY_RECORD`. `valid_from`/`valid_until` are date strings from the model, converted by `_parse_date_to_ms` to UTC epoch ms
(day-first formats are tried before month-first, so `01/02/2026` is 1 Feb). It strips ordinals and lead-ins ("valid till"), accepts
`Sept`, 2-digit years and month-only dates; `end=True` (valid_until) is 23:59:59 and month-only means the last day. Years outside 2000-2100 and
ranges give 0; a start after the end blanks both. Parsed values are ms internally; `_hydrate_one` outputs **seconds** (`_to_seconds`), which is what production stores (checked 2026-12-24: all 13,953 stored `valid_until` are seconds). The page value wins over the request-level
fallback in `_hydrate_one`. `_derive_merchant`: `merchant_name`, else the title minus offer-style leaders ("Dine at X" gives X), else the
source hostname, else `"Unknown"`.

## Category, location, coordinates

- The six categories are defined in `SCHEMA_DESC` (by what the merchant sells; `others` unless one clearly fits). `_normalize_category` maps only
  unambiguous synonyms; anything else becomes `others`. Rules follow the old `fixcategories` script (miles and flight insurance = flights).
- `location` is asked as the most specific place the page states; `""` if none, `; ` between venues.
- `_split_venues` turns each named venue into its own record (rules taken from bnfits `fetch_card_benefits.go` `expandLocations` and
  `hydrate_benefit_locations.go`): emirates or "online" are never split, and a chain with no venue named stays one record with no pin. The bnfits
  dedup currently re-merges same title+type across branches, so the app needs a change to keep them.
- `build_page_snapshot` returns `map_links` (map URLs and embeds, `data-lat`, JSON-LD geo, max 30) and the prompt lists them. Coordinates from
  the model survive only if both appear, with 3+ decimals and next to each other, in the prompt (`_coords_in_source`; a UAE lat/lon swap is undone).
- Not verified: how much the new prompt improves category or location on real pages (needs a live LLM run).

## Card attribution

1. The model sets `card_name` only when the page explicitly names a card; otherwise it leaves it empty.
2. Python fans out empty ones (`_fanout_universe_for`), first match wins: `card_filter` (just that card); `crawl_set` mode with page hints (the cards whose
   crawl reached the URL); all input cards; page hints; `[""]`. Checked with a stubbed model: with no input cards the hints are used, with neither the
   card is `""`.
3. `card_filter` drops records the model tied to a different card. `run_scrape` sets it to the card name automatically when the request has exactly
   one card and no explicit `card_filter` (which is the bnfits payload), so another card's deal is no longer stamped with this card's id. Matching
   (`_card_matches_filter`) compares word sets, ignoring "credit card", "the", "by", "and" and word order; one name's words must all be inside the other's
   (`Solitaire` ~ `Mashreq Solitaire Credit Card`, `Visa Infinite` ~ `Infinite Visa`; `Emirates NBD Platinum` !~ `Emirates NBD Visa Infinite`). "All"/"any" are ignored, so `All ADCB credit cards` covers `ADCB TouchPoints Platinum`
   (`All ADCB Gold cards` does not). Still dropped: the same label when the request name lacks the bank (`Platinum`), and network-wide ones (`All Visa cards`). Deals naming
   no card are kept and fanned out to the request card. The extractor's filter block also keeps offers for everyone, all customers or a whole card
   network (2026-12-24, `known-issues` 31), but the model decides, so this is not guaranteed. The router also gets the target card and marks other cards' own pages IGNORE (`llm_classify_urls`).
   Multi-card seeds without a filter keep the old behaviour (`known-issues` 2).
4. `program_name` and `tier` add a loyalty block with a broad definition of "benefit" (experiences, redemptions, tier perks, earn
   accelerators) and, for a tier, an inclusive lower-tier rule. Tier filtering is done only by the model; Python never re-checks it.
   The loyalty block names the field `merchant` where the schema field is `merchant_name`.

## Hydration shape (`_hydrate_one`)

`card_id, title, merchant, merchant_image_url, benefit_type, category, value, bank_id, location, source_url, benefits_url, description, terms,
scrape_type, benefit_latitude, benefit_longitude, valid_from, valid_until, created_at, updated_at` (dates in epoch seconds, timestamps ms). Names mirror the Go BSON tags
of the `Benefits` struct (per the `_test_api.py` docstring; the struct itself is not in this repo), and `test_hydrate_to_benefits` pins them. `card_name`,
`needs_geocoding`, `is_chain` and `merchant_name` are not in the hydrated output.
