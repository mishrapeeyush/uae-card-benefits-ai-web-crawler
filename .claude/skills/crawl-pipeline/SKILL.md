---
name: crawl-pipeline
description: Use when working on how a scrape runs end to end: run_scrape, Stage 1 crawl and router classification, Stage 2 hydration and output.json, Stage 3 (image check + Serper geo in parallel), per-job ContextVars, stats and cost estimate, the CLI, or the files a job writes.
---

# Crawl pipeline (`scrap.py`)

`api._run_job` (async jobs), `api.scrape` (legacy sync) or CLI `main()` call `scrap.run_scrape(seeds, query, output_dir, ...)`.
It needs `XAI_API_KEY` or raises. It sets per-job ContextVars (`_output_dir_var`, `_log_fp_var`, `_llm_stats_var`), so concurrent
jobs in one process get separate files, logs and stats. Shared across jobs: the global `CONFIG` dict, the xAI client and `_extract_sem`
(8 in-flight extractor calls). Do not mutate `CONFIG` per job. `seeds` is `[(url, card_name)]`; the API always sends one seed.

## Stage 1: crawl + classify (`stage1_crawl_and_classify`)

- `max_iterations` defaults to 3 (the API allows 1-10). Each iteration is one `URLCollector.crawl_batch` (it returns early without a browser if the
  queue is empty): launch Chromium, 12 tabs,
  visit the queued URLs, run `paginate_and_collect_html` on each (see `page-expansion`), collect links with
  `extract_links_with_context`, filtered by the `SKIP` regex and `same_domain`. The domain comes from the first seed's full netloc.
  A worker exits after 8 s with an empty queue; discovered links are not queued inside a batch, only between iterations.
- `llm_classify_urls` (router model, 25 URLs per batch, sequential) labels each new link `LEAF | BRANCH | BOTH | IGNORE`. A batch error
  makes every URL in it `BOTH`; URLs the model did not return also default to `BOTH`.
- `LEAF`/`BOTH` join the extract set. `BRANCH`/`BOTH` that are unvisited are re-queued, capped at 50 per iteration. The seed URL is
  always in the extract set. The loop ends when nothing new is discovered or no branches remain.
- While crawling, a visited page that is already in the extract set (the seed, and BOTH pages) has its page snapshots and API bucket kept in
  `URLCollector.snapshots`; `stage1_crawl_and_classify` returns them as its 5th value and `run_scrape` hands them to the `Hydrator`.
  Not persisted, so `--skip-crawl` reruns do not have them.
- Writes `urls_leaf.json`, `urls_branch.json`, `urls_cards_map.json` and `urls_leaf_only.json` (strictly-LEAF URLs) into the job dir;
  `--skip-crawl` reruns read them back.

## Stage 2: hydrate (`Hydrator`)

- Reopens every extract URL in a fresh browser (12 tabs) and runs `paginate_and_collect_html`, except URLs whose snapshots Stage 1 already
  kept (`Hydrator.preloaded`, popped on use; log line `reusing N snapshot(s) from Stage 1`); strictly-LEAF URLs skip filter
  enumeration. Then one `extract_with_llm` call per page snapshot (see `extraction-card-attribution`), concurrent behind `_extract_sem`.
  JSON API responses intercepted while the page loads (URL contains a deal/offer/promo-style keyword, max 20) are shared by every
  snapshot of that URL.
- `append_records` dedups on `record_hash` (md5 of card|merchant|title|value|location|benefit_type, ignoring case, punctuation and a trailing "UAE", plus both dates and the numbers in description and terms), maps with `_hydrate_one` when
  `hydration_opts` is set, and streams into `output.json` as a hand-written array: `[` in `Hydrator.__init__`, `]` after `run()`.
  The constructor truncates the file, so a `--skip-crawl` rerun overwrites the previous output.

## Reworded duplicates (between Stage 2 and 3)

`merge_reworded_duplicates` groups records that agree on card, merchant, location, the numbers in title and value, benefit type and dates, and asks
`router_model` which in a group are the same offer (`_DEDUP_SYSTEM`). A merge also needs one record's condition numbers to be a subset of the
other's. Any LLM error keeps everything. Its calls are not in `router_calls` (tokens are counted). Titles naming different tiers never merge. Real model on the old audit's pairs: 30 of 30
sampled merges read as the same perk (90 of 360 gated pairs merged). On the old
audit's labelled pairs only 114 of 506 "duplicates" pass the gate (old records have generic locations and no value field).

## Stage 3: image check + Serper geo (parallel)

When `hydration_opts` is set, `run_scrape` gathers `imagecheck.validate_records` (always; see `image-check`) and, when `enrich_serper` is set and a key exists (request `serper_api_key`, else
`SERPER_API_KEY`), `serper.enrich_records` (geo only; `serper-enrichment`), then rewrites `output.json` once. The CLI passes no
`hydration_opts`, so the CLI emits raw records and never runs Stage 3 (`--no-enrich` has no effect).

## Result

`run_scrape` returns `(records, stats)`. Stats: router/extractor call counts, in/out tokens, `elapsed_seconds`, `records`, `output_dir`
and `cost_estimate_usd` low/high from prices hard-coded in `run_scrape`. The API adds `wall_seconds`, `benefits_count`, `job_id`.
`run_scrape` accepts `headless` and `max_pagination` and ignores both (the engine reads `CONFIG`).

## CLI

`python scrap.py --url ... --card-name ... --query ...` (or `--cards cards.json` for several seeds), plus `--skip-crawl`,
`--skip-hydrate`, `--max-iterations`, `--max-pagination` (sets global `CONFIG`), `--headful`, `--fanout-mode`, `--card-filter`,
`--program-name`, `--tier`, `--no-enrich`. Artifacts go to the current directory.
