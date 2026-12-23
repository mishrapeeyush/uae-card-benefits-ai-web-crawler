---
name: image-check
description: Use when working on imagecheck.py or merchant_image_url handling: the Stage 3 check that a scraped image opens and is not black or blank, the image_ok field, or deciding where image generation or fallback should live.
---

# Image check (`imagecheck.py`)

Stage 3 in `run_scrape` runs `validate_records` and Serper geo **in parallel** (`asyncio.gather`); they write different fields of the same record dicts.
Only when `hydration_opts` is set (so never from the CLI). The image check runs even with no Serper key or `enrich_serper=false`.

- Input: `merchant_image_url` from the LLM's `image_url` (see `extraction-card-attribution`). One fetch per distinct URL, 8 at a time via
  `asyncio.to_thread`, `Referer` = the record's `source_url`.
- `_fetch`: http(s) only, host must resolve to public IPs (loopback, private, link-local, reserved rejected), redirects followed manually (max 3, each hop
  re-checked), 8 s timeout, 5 MiB cap, status 200 only. `data:` URIs are rejected (not http).
- `_judge` (Pillow decode): short side >= 200 px, aspect <= 4, transparency composited on white, then a 64x64 luminance check: mean < 15 with stddev < 12
  is "black", stddev < 6 is "blank" (any solid colour). Thresholds mirror bnfits' venue-photo floor (200 px, aspect 4); the pixel check is new, bnfits has none.
- Output: every record gets `image_ok` (bool). A failing URL is cleared to `""` so a downstream step can generate or find one. `image_ok` is added in
  Stage 3, not in `_hydrate_one`, so the pinned Benefits field list is unchanged; it is an extra key in `output.json` and the API records.
- Serper no longer backfills images (removed with its blocklist); a record without a usable image leaves the crawler empty. Fallback generation is
  intentionally NOT in this service: see `bnfits-integration`.

Verified (probe, scratchpad, 2026): black/white/transparent/small/extreme-aspect/HTML bodies rejected, a noise photo accepted; loopback, metadata IP and
`file://` rejected; local HTTP server with a 302 and a 404: 6 distinct URLs at 0.5 s each finished in 1.0 s (parallel). Not verified: behaviour on real bank
CDNs (hotlink protection, bot walls may reject the fetch and clear a good image), a full live scrape, DNS-rebinding between check and fetch.
