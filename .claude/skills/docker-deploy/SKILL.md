---
name: docker-deploy
description: Use when changing the Dockerfile, docker-compose.yml, requirements.txt, environment variables, resource limits or healthcheck, adding a runtime module, or running the service in a container.
---

# Docker and deployment

- `Dockerfile`: `python:3.12-slim-bookworm`, installs `ca-certificates` and `curl`, `pip install -r requirements.txt`,
  `playwright install --with-deps chromium`, then `COPY scrap.py api.py serper.py imagecheck.py ./` (an explicit list: **a new runtime module must be added
  there**). Runs as root. Port 8000. Healthcheck calls `/healthz` every 30 s. Command: `uvicorn api:app --host 0.0.0.0 --port 8000 --workers 1
  --timeout-keep-alive 43200 --log-level info`. `--workers 1` is required because job tracking is process-local.
- `docker-compose.yml`: builds image `card-benefits-scraper:latest`, container `card-benefits-scraper`, `env_file: .env`, port `8000:8000`,
  `restart: unless-stopped`, memory limit 4G / reservation 1G, `/tmp` as a 2G tmpfs (job dirs live there), same healthcheck. The compose comment sizes
  12 tabs for a single job; each job starts its own browser. Not verified here: whether tmpfs usage counts against the memory limit (not tested).
- `.dockerignore` excludes `*.md`, `_test_*.py`, `.env*`, `.venv`, run outputs and `.git`, so docs and tests never enter the image.
- `requirements.txt`: playwright, beautifulsoup4, openai, python-dotenv, fastapi, uvicorn, pydantic, requests, all `>=` and unpinned, so the Playwright
  and Chromium versions can change between builds. pytest is not listed; httpx is not listed either and is present in the venv only as a dependency of
  `openai` (`pip show httpx`: Required-by openai). The local venv has Playwright browsers `chromium-1208` and `chromium-1243` installed.
- Environment: `XAI_API_KEY` (required), `SERPER_API_KEY` (optional). `.env` is gitignored and absent from every commit; pass it with `env_file` or
  `--env-file`, never bake it into the image, never print it.
- Compose ports and limits are for one host; there is no Kubernetes or CI config in this repo.
