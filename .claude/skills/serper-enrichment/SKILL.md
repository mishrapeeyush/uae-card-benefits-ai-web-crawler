---
name: serper-enrichment
description: Use when working on serper.py: Stage 3 enrichment, backfilling benefit_latitude/benefit_longitude, the self-referential merchant skip, the Serper cache or API key handling.
---

# Serper enrichment (`serper.py`)

`enrich_records(records, api_key, log_fn, max_concurrency=8)` mutates the hydrated records in place. `run_scrape` calls it only when
`enrich_serper` and `hydration_opts` are set and a key exists (request `serper_api_key`, else `SERPER_API_KEY` after `load_dotenv`); with no key it
logs a skip. Records need the Benefits-shaped fields (`merchant`, `location`, `title`, `source_url`).

- Geo: needed when `benefit_latitude` and `benefit_longitude` are both 0 and `merchant` is non-empty. `places_lookup` posts `"<merchant>, <location>"`
  to `https://google.serper.dev/places` and takes the first hit.
- Images: no longer backfilled. `image_lookup` and the host blocklist were removed; images are checked in `imagecheck.py` (see `image-check`) and
  generated or found downstream (see `bnfits-integration`).
- Cache: one future per (merchant, location); at most 8 requests in flight via `asyncio.to_thread`. Runs concurrently with the image check.
- Self-referential skip (`_is_self_referential`): when the cleaned merchant and the first label of the source host contain one another (both >= 4
  chars) the record is skipped, on the theory that it is a bank-level benefit with no outlet.
- Any exception in a lookup returns `None`, so a bad key, quota or rate limit looks like "no result" and the miss is cached for the job.
  The summary log line shows API-call and cache-hit counts, not failures.

Known defects: over-broad self-referential skip (`known-issues` 13), swallowed errors (14).
