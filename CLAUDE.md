# benefits-ai-crawler

Python service (FastAPI + Playwright + xAI Grok) that crawls a bank or loyalty-program offers site, classifies links and extracts offers with an
LLM, and returns records shaped like the Go `Benefits` struct, optionally backfilled with lat/long from Serper, with a check that the scraped merchant image opens and is not black. Exposed as an
async job API (`api.py`) and a CLI (`scrap.py`). Files: `scrap.py` (whole engine, ~3,070 lines), `api.py`, `serper.py`, `imagecheck.py`, `validate.py` (stale,
unused), `_test_api.py`, `Dockerfile`, `docker-compose.yml`.

## Git workflow

- Remote is **GitHub** (`mishrapeeyush/uae-card-benefits-ai-web-crawler`), default branch `main`. Work on a branch, push it, open a PR into
  `main`; history shows branch -> PR -> `Merge pull request #N`. Never push directly to `main`.
- Do not commit or push unless asked, and get a fresh go-ahead for every push.
- Keep PR diffs minimal. Verify locally, but do not commit throwaway tests, probe scripts or dummy files.

## Debugging and evidence

Every claim is measured (log line, probe output, code path) or says "not verified". No guessing a cause from a symptom; say what was checked and
what was not. A real scrape spends xAI money and takes minutes to hours: run one only when asked, on a small seed with `--max-iterations 1`. Probe
scripts and scratch output go in the scratchpad and are deleted afterwards.

## Secrets

Never print, log, commit or paste `.env` values, `XAI_API_KEY`, `SERPER_API_KEY` or a request's `serper_api_key`. `.env` is gitignored and has
never been committed. Pass keys to containers with `env_file`/`--env-file`.

## Code conventions

- Per-job state goes through the ContextVars in `scrap.py` (`_output_dir_var`, `_log_fp_var`, `_llm_stats_var`). Do not add module-level mutable
  state a concurrent job could clobber, and do not mutate the global `CONFIG` per job.
- Keep the Benefits field names in `_hydrate_one` stable; they mirror the Go `Benefits` BSON tags (per `_test_api.py`) and `test_hydrate_to_benefits` pins them.
- A new LLM-visible field goes into both `SCHEMA_DESC` and `EMPTY_RECORD`, or it is dropped.
- Anything that clicks in the page can navigate away; check `page.url` after a new click strategy.
- A new runtime module must be added to the `COPY` line of the `Dockerfile`.
- Match the neighbours: before writing a function, open a sibling and copy its shape (logging through `log()`, error handling, naming).
- Comments: only a short "why" the code and names cannot show; remove what your change made dead.
- Run `python _test_api.py` before finishing (it currently fails at T2, a known issue; do not make it worse).

## Skills (`.claude/skills/`)

Detailed, topic-specific knowledge lives in skills, not here. This file keeps only rules that apply to every change. Load the matching skill
with the Skill tool **before** working in its area, and reload it if the code changed since.

| Skill | Load when |
|---|---|
| `crawl-pipeline` | `run_scrape`, Stage 1/2/3, router, hydrator, `output.json`, stats, the CLI |
| `page-expansion` | pagination, load-more, filters, fingerprints, link filtering, browser-side JS |
| `extraction-card-attribution` | prompts, schema, `card_name` fan-out, `card_filter`, tier, dates, `_hydrate_one` |
| `scrape-api` | `api.py` routes, request fields, job state, cancel/delete |
| `serper-enrichment` | `serper.py`, geo backfill, self-referential skip |
| `image-check` | `imagecheck.py`, `image_ok`, merchant image validation |
| `bnfits-integration` | what the Go consumer `on-demand-bnfits` does with our output; image generation, dedup and persistence live there |
| `docker-deploy` | Dockerfile, compose, requirements, env, limits |
| `testing` | writing or running tests, probing a bug, reporting what was verified |
| `known-issues` | before changing behaviour, fixing a bug, reviewing, or when output is missing, wrong or costly |

Maintaining skills:

- Each skill is `.claude/skills/<name>/SKILL.md` with `name` and `description` frontmatter; the description says when to load it. One topic per
  skill, kebab-case name.
- When code is added, changed, renamed or removed, or you learn something durable about an area (a verified behaviour, a gotcha, a changed rule),
  update the matching skill in the same change, before reporting the task done. Create a new skill when the topic has none, and delete a skill
  (and its table row) when its feature is removed. Remove statements the change made false. Re-grep any line number you cite.
- When you fix an item in `known-issues`, mark it FIXED with the date and commit instead of deleting it; when you find a new defect, add it there
  with its evidence label (Reproduced or Inspection) and location.
- Do not add topic detail to this file, and do not create separate audit or report markdown files. If a rule here changes (git, secrets,
  conventions), update this file too.
- In the final message of a task, say which skills were updated, or that none were affected.
