---
name: scrape-api
description: Use when working on api.py: the /scrape and /scrape/jobs routes, ScrapeRequest fields, job state on disk, cancel/DELETE, startup orphan handling, response shapes, or calling the service from another system.
---

# Scrape API (`api.py`, FastAPI, version 1.1.0)

## Routes

- `POST /scrape/jobs` -> 202 `{job_id, status:"running"}`. Beyond the pydantic field types and `max_iterations` range, only `fanout_mode` is validated. Creates the job dir, writes `state.json`, starts
  `_run_job` as an asyncio task kept in `_RUNNING_TASKS`.
- `GET /scrape/jobs/{id}` -> `{job_id, status running|done|failed, created_at, updated_at, benefits?, stats?, error?, traceback?}`; 404 if unknown.
  A `done` response carries the full `benefits` list on every poll.
- `GET /scrape/jobs` -> `{total, counts, jobs[]}` scanned from disk; `in_memory` says whether this process still tracks the task; a dir with no
  readable state shows status `unknown`.
- `DELETE /scrape/jobs/{id}` -> 204, idempotent: pops and cancels the task, removes the dir.
- `GET /healthz` (used by the Docker healthcheck). Legacy blocking `POST /scrape` -> `{benefits, stats, job_id}`, or 500 with
  `{detail, job_id, output_dir, traceback}`; it removes its dir unless `keep_artifacts`.
- No authentication on any route and no URL validation (`known-issues` 1).

## Request (`ScrapeRequest`)

Required: `url`, `card_id`, `bank_id`. Optional: `card_name`, `card_filter`, `query` (default "credit card benefits and offers"), `program_name`,
`tier`, `scrape_type` ("auto"), `valid_from`, `valid_until` (epoch seconds; ms is converted), `max_iterations` (1-10, default 3), `max_pagination`, `fanout_mode`
(`all_input` default | `crawl_set`), `headless`, `enrich_serper` (true), `serper_api_key`, `keep_artifacts` (sync only). `headless` and
`max_pagination` are accepted and have no effect. `card_id` and `bank_id` are stamped on every record; `card_name` is only LLM context and
fan-out input.

## Job state

State is `state.json` in `<tempdir>/scrape-<job_id>/`, written atomically (tmp file + `os.replace`). The job id is `job-<12 hex>`. The terminal
state survives a restart only if the dir does; in Docker `/tmp` is a tmpfs, so a container restart loses everything. On startup every
`running` state is rewritten to `failed` ("scrapper process restarted before job completed"). Nothing expires; the client must DELETE.
`_RUNNING_TASKS` is a module-level dict, and the Dockerfile starts uvicorn with `--workers 1`. In `docker-compose.yml` `/tmp`, where the job dirs live,
is a tmpfs mount.

## Gotchas

- `_run_job`'s `CancelledError` handler writes a `failed` state, which recreates the dir a DELETE just removed (`known-issues` 5).
- There is no cap on concurrent jobs; each one starts its own browser (`known-issues` 4).
- Errors return `traceback` to the client.
