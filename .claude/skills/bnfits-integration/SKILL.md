---
name: bnfits-integration
description: Use when changing what the crawler returns, thinking about who calls it, or deciding where image generation, dedup or persistence should live. Maps the sibling Go repo on-demand-bnfits (card add flow, workers, image pipeline, scripts) and the old vibe_folder copies.
---

# The consumer: `on-demand-bnfits` (Go, sibling folder, read-only for us)

Path on this machine: `/Users/apple/Documents/SH X OND/On Demand/on-demand-bnfits` (module `bitbucket.org/shisheodev/bnfits`). Facts below were read
from its code (HEAD `39d634e`), not run in production. Re-check before relying on a line.

## How it calls this service
1. Card created (`logic/card/create.go` `AddCard`) -> `StartPostCreateCardPipeline` (`logic/benefits/post_create_card.go`): LLM fills card URL, network and loyalty
   metadata (`hydrate_card_metadata.go`), then enqueues `ScrapeCardBenefits`. Re-scrape triggers: card activate, admin and client `benefits/sync.go`. The
   scheduler (`workers/scheduler.go`) registers only `DeleteExpiredBenefits` (03:00 Asia/Dubai): no scheduled re-scrape, rehydrate or image job.
2. `workers/.../scrape_card_benefits.go` builds one sub-job per card URL, loyalty URL and network URL (visa/mastercard/amex pages hard-coded), skips
   fresh ones (`BenefitURLStaleDays = 120`), at most 6 URL scrapes at once, and posts to `POST /scrape/jobs` via `providers/universalscrapper`
   (default base `http://byom-bnfits-crawler.compute-byom.on-demand.io`).
3. `buildScrapeRequest` sends only `card_id, bank_id, card_name, url, headless=true, keep_artifacts=true` (+ `program_name`/`tier` for loyalty and network).
   **No `card_filter`, `enrich_serper`, `serper_api_key`, `max_iterations`, `query`, `fanout_mode`**, so crawler defaults apply (`known-issues` 2).
4. `PollScrapeBatch` every 10 min up to 36 h, 2 sub-job retries; on done `convertScrapperBenefits` maps our records (including `merchant_image_url`; an
   unknown key such as `image_ok` is not mapped, not verified whether it is ignored or errors), `persistTypedBenefits` writes
   card/loyalty/network collections, then `DeleteJob` on this service.
5. `finalizeBatch` -> `ReplaceBenefitsForCard` (`logic/benefits/delete.go`): **DeleteMany by card_id then InsertMany**, new `_id`s every scrape. Then
   `RefineBenefitsForCard` (`dedup.go`): UAE scope filter, dedup (deterministic + LLM), sanitize, categories, `refineBenefitImages`.

## How it can undo our field quality (by code, 2026-12-24, not run)
- Units: the app stores and compares seconds. FIXED in the crawler (2026-12-24): `_hydrate_one` emits `valid_from`/`valid_until` in seconds.
- Production snapshot (read-only, 2026-12-24): 42,479 benefits, 116 cards; `valid_until` all seconds or 0; `created_at` mixed ms/seconds;
  `others` 59%; locations: 47% region only, 29% online/worldwide, 23% venue or area; app dedup leaves few exact repeats (114 rows).
- Category: `bestCategory` (`dedup_helpers.go`) re-guesses every `others` by substring ("spa" in "Workspace", "miles" in "Smiles"); aliases map
  `shopping` to food, `travel` to flights, `lifestyle` to fashion.
- Dedup, `main`: merges same merchant+title across branches, merges on a shared image, keeps the longer location text even when it is the broad one,
  and resets `valid_until` to 0 if either row has none (the last one is unchanged on the branch).
- Dedup, merged to `main` 2026-12-24 (`8e012d0`, deployed to production): `differentBranches` keeps records apart at every merge point
  (exact passes, both similarity predicates, LLM clusters) when both name a place and the names differ, the emirates differ or the pins are over 1 km
  apart; broad ("UAE", "Online") rows still merge into a venue; image-URL merging and the cross-row image strip/share steps are removed. Rows
  already merged in the database only come back with a re-scrape. `scripts/fetch_card_benefits.go` there has its own copy of the old rules
  (no branch check, still merges on a shared image), and a configured `dedupBenefitsClusterPrompt` replaces the default prompt, leaving only the code guard. The same refine runs after the worker combines card, loyalty and network results.
- LLM dedup on one dev card (2026-12-24, in memory, nothing written; test key): 524 rows after the rules -> 486. About a third of the remaining
  same-merchant same-location pairs (30 sampled) were reworded duplicates, the rest different perks; a shared photo was mostly on different perks.
  The dev `config.json` xAI key was rejected, so refine skips LLM merging there (it only logs); production key not verified. The card's stored rows
  also held other cards' perks.

## Image handling there (`logic/benefits/image_*.go`)
- Refine order for a missing image: Serper image candidates (LLM-planned queries) -> Clearbit brand logo -> Wikipedia thumbnail -> Google favicon. It never
  generates an image.
- `verifyMerchantImageURL` (`image_validate.go`): opens (200/206, image content type, magic bytes), decodes, short side >= 200 (venue) / 64 (logo), aspect <= 4.
  **No black/blank pixel check** (probe: a solid black 800x600 JPEG passes). The LLM check sends the URL as text, not the pixels, and fails open.
- `isUnsuitableMerchantImage` / `stripGenericImageURLs`: an image hosted on the benefit's own `source_url`/`benefits_url` host (subdomains included) is
  stripped unless the host is protected or trusted. Probe: `www.`, `cdn.` and apex `emiratesnbd.com` all rejected for an `emiratesnbd.com` source. So
  an original-site image that passes our check can still be dropped by bnfits unless that rule is relaxed for images with `image_ok=true`.

## Image generation there
- Service path: admin `POST` rehydrate -> asynq `rehydrate_benefits` -> `logic/benefits/rehydrate.go` (`RehydrateBenefits(ctx, collection, force)`, 72 h
  timeout, concurrency 8). Per doc: already on our Azure container -> HTTP check only; other URL -> vision model good/bad (`grok-4.3`/Groq enum); bad or empty
  -> xAI `images/generations` (`grok-imagine-image-quality`, 16:9, 2k, prompt without text/logos, generic-prompt retry on moderation failure) -> JPEG q82 ->
  Azure `merchant-images/<docID>.jpg`; sets `merchant_image_url`, `is_image_updated`, `image_audit_at`. Resume skips docs with those marks.
- Scripts in `scripts/` (all `//go:build ignore`): `rehydrate_benefit_images_and_categories.go` (newest: Aug 25 commit, resume + failures appended to
  `scripts/failed-jobs-<collection>.json` + `ids`/`ids_file` retry; HTTP server on `:$PORT` with `POST /run`), `regen_images.go` (few flags: `--keyword`,
  `--apply`, `--limit`, `--concurrency`, `--image-model`, `--vision-model`, `--collection`, `--recheck-azure`, `--empty-only`; dry run by default).
- Old copies in `/Users/apple/Documents/SH X OND/Vibe Coding/vibe_folder/`: `bnfits-logo-updation/benefits-rehydration-go/main.go` (Jun 22, the same logic;
  the bnfits script is a port of it) and `index.js` (Node version with CLI flags `--resume --ids-file --skip-images --skip-categories --migrate-base64`).
  `vibe_folder/bnfits scripts/` (migrate, fixcategories, hydratevaliddates, hydratelocations, auditdupes) has no image generation (grep).

## Decision (agreed with the user, this branch)
Generation stays out of this crawler. The crawler returns the original-site image only if it opens and is not black (`image-check`) and leaves it empty
otherwise; bnfits fills empties via its rehydrate path. Open gaps on the bnfits side (by code, not runtime-verified): refine's image chain and same-host
rule ignore `image_ok`; `ReplaceBenefitsForCard` wipes generated images on every rescrape (keyed by `_id`); nothing schedules rehydrate.
- A new crawler fix does not clean stored card rows by itself (read at bnfits `8e012d0`): a card URL scraped within `BenefitURLStaleDays` (120) is not
  re-scraped, `fillSubJobFromDB` reuses `card_benefits` rows with that `benefit_url`. A fresh non-empty scrape replaces only rows under the same
  URL. The app sends one `card_name` per job and no `card_filter`, so the crawler defaults the filter to that card.
