---
name: testing
description: Use when writing or running tests, verifying a change without a full live scrape, probing a suspected bug, or reporting what was and was not tested.
---

# Testing a change

## What exists

`python _test_api.py` (its own runner; pytest is not installed in `.venv`). It sets `XAI_API_KEY=test-stub` and stubs `run_scrape`; no network or browser.

- T1 `test_hydrate_to_benefits` passes: pins the `_hydrate_one` field mapping.
- T2 `test_api_contract` **fails** with `KeyError: 'card_id'`: the stub returns raw records but hydration happens inside `run_scrape`, so the
  assertions are about the wrong layer. `.pytest_cache/lastfailed` shows the same.
- T3 `test_parallel_isolation` is an `async def`; the file's runner calls it with `asyncio.run` after T2, so it never runs while T2 fails. Run on its own
  (`asyncio.run(test_parallel_isolation())`) it passes.
- No LLM or xAI spend is needed to test crawl logic: stub `scrap.llm_call` (router: answer by system prompt `navigation classifier`; extractor: parse `Offer X:` lines from the
  prompt's `Main text (from DOM):` block), serve a local site from `http.server` (a `file://` or `127.0.0.1` seed is accepted), call `run_scrape(skip_crawl=False, ...)`, and
  diff old vs new by loading `git show <rev>:scrap.py` as a second module. Count server hits per path to see page loads. Used for `known-issues` 3 and 10. This proves
  plumbing and coverage, not LLM quality; near-duplicate wording from chunk overlap needs a real model.
- Nothing covers pagination, fingerprinting, router parsing, fan-out or `card_filter`, date parsing, Serper helpers, or job cancel/orphan/delete.

## How to verify

- The pure functions are cheap to test directly: `_next_url_by_param`, `same_domain`, `SKIP`, `_parse_date_to_ms`, `parse_json`,
  `_card_matches_filter`, `record_hash`, `_derive_merchant`, `serper._is_self_referential`, `imagecheck._judge` (feed it generated Pillow images; `check_image_url` needs a local HTTP server and `imagecheck._host_is_public` patched, since loopback is rejected). Import `scrap` with
  `XAI_API_KEY` set to a stub.
- API behaviour: `fastapi.testclient.TestClient` with `api.scrap.run_scrape` replaced by an async stub (as `_test_api.py` does). Job dirs land in the
  system temp dir as `scrape-job-*`; delete the ones your probe made.
- Browser behaviour can be probed without a real site: serve small pages from a `http.server` thread on 127.0.0.1 and drive them with
  `async_playwright()` (Chromium is installed locally). Navigate with `page.goto` before calling `paginate_and_collect_html`, as the workers do.
  Stub `scrap.llm_call` to test extraction without the xAI API.
- A real scrape spends xAI money and takes minutes to hours. Use `--max-iterations 1` on a small seed, run it only when asked, and never put
  `.env` values in a command or log.
- Probe scripts go in the scratchpad, not the repo. Delete throwaway tests and outputs before finishing; `git status` should list only the files
  you meant to change.

## Reporting

Say what ran for real and what did not: stubbed unit tests, a stubbed API probe, and what stays unverified (live sites, live LLM output, a real
browser). Do not call a change tested end to end unless a real scrape ran.
