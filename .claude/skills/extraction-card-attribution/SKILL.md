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

## Schema

`EMPTY_RECORD` is the allow-list: any other key in the model's output is dropped silently. A new LLM-visible field goes into both
`SCHEMA_DESC` and `EMPTY_RECORD`. `valid_from`/`valid_until` are date strings from the model, converted by `_parse_date_to_ms` to UTC epoch ms
(day-first formats are tried before month-first, so `01/02/2026` is 1 Feb); unparseable gives 0. The page value wins over the request-level
fallback in `_hydrate_one`. `_derive_merchant`: `merchant_name`, else the title minus offer-style leaders ("Dine at X" gives X), else the
source hostname, else `"Unknown"`.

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
   no card are kept and fanned out to the request card. The router also gets the target card and marks other cards' own pages IGNORE (`llm_classify_urls`).
   Multi-card seeds without a filter keep the old behaviour (`known-issues` 2).
4. `program_name` and `tier` add a loyalty block with a broad definition of "benefit" (experiences, redemptions, tier perks, earn
   accelerators) and, for a tier, an inclusive lower-tier rule. Tier filtering is done only by the model; Python never re-checks it.
   The loyalty block names the field `merchant` where the schema field is `merchant_name`.

## Hydration shape (`_hydrate_one`)

`card_id, title, merchant, merchant_image_url, benefit_type, category, value, bank_id, location, source_url, benefits_url, description, terms,
scrape_type, benefit_latitude, benefit_longitude, valid_from, valid_until, created_at, updated_at` (epoch ms). Names mirror the Go BSON tags
of the `Benefits` struct (per the `_test_api.py` docstring; the struct itself is not in this repo), and `test_hydrate_to_benefits` pins them. `card_name`,
`needs_geocoding`, `is_chain` and `merchant_name` are not in the hydrated output.
