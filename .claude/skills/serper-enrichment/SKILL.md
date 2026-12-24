---
name: serper-enrichment
description: Use when working on serper.py: Stage 3 enrichment, backfilling benefit_latitude/benefit_longitude, the self-referential merchant skip, the Serper cache or API key handling.
---

# Serper enrichment (`serper.py`)

`enrich_records(records, api_key, log_fn, max_concurrency=8)` mutates the hydrated records in place. `run_scrape` calls it only when
`enrich_serper` and `hydration_opts` are set and a key exists (request `serper_api_key`, else `SERPER_API_KEY` after `load_dotenv`); with no key it
logs a skip. Records need the Benefits-shaped fields (`merchant`, `location`, `title`, `source_url`).

- Geo: needed when both coordinates are 0, `merchant` is non-empty, `location` is not online/e-commerce/website/app-only and has no `;`, and `benefit_type` is not `insurance`. `places_lookup` posts `"<merchant>, <location>"` to `https://google.serper.dev/places` and returns all candidates.
- `pick_place` accepts a candidate only if: the name matches (every distinguishing word of the merchant is in the title or the offer's area;
  "Restaurant, Hotel" may pin the parent hotel/mall, as the old scripts did); the address does not name a different emirate; a point outside the
  UAE is backed by a word of the location; and a venue or area named in the location shows up in the candidate (else "stated place not
  confirmed"). No branch named for an `is_chain` merchant, or equal candidates over 0.3 km apart, gives no pin (0,0).
- When pinned and `location` had nothing below emirate level ("UAE", "Dubai"), `location` becomes the place address.
- `_is_chain` is a private key set by the Hydrator for Stage 3 and popped in `run_scrape`.
- Replay (2026-12-24, old text locations) on the `hydratelocations` checkpoint's Places candidates: of 4,288 it had verified, 2,723 accepted
  (63%), 2,703 of them within 0.3 km. Most refusals are a correct place whose address omits the stated area, or a distinct outlet name that the
  title lacks. An LLM verification step (as those scripts had) would recover many; not built. Not verified: a live Serper call with this code.
- Second check (`_verify_places`, `verify_fn` = `extractor_model`): offers refused as "stated place not confirmed" or "no candidate matches"
  are asked about in batches of 20, one question per merchant+location, choosing only among candidates that pass `possible_places` (emirate,
  country). Unnamed chains and several-branch cases are never sent. Failure leaves them unpinned. Measured on 400 places the old checkpoint had verified that the rules
  refused: 331 recovered, 68 left unpinned, 1 different; 0 of 28 old-rejected pinned (22 calls, 36 s). No live Serper call (no key).
- Images: no longer backfilled. `image_lookup` and the host blocklist were removed; images are checked in `imagecheck.py` (see `image-check`) and
  generated or found downstream (see `bnfits-integration`).
- Cache: one future per (merchant, location); at most 8 requests in flight via `asyncio.to_thread`. Runs concurrently with the image check.
- Self-referential skip (`_is_self_referential`): the merchant equals a label of the source host (ignoring `bank`/`islamic`/`alislami`/`uae`), or is a card network (Visa, Mastercard, Amex).
- Any exception in a lookup returns `None`, so a bad key, quota or rate limit looks like "no result" and the miss is cached for the job.
  The summary log line shows API-call and cache-hit counts, not failures.

Known defects: swallowed errors (`known-issues` 14).
