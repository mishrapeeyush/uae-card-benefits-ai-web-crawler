ARG PLAYWRIGHT_VERSION=v1.50.0-jammy
FROM mcr.microsoft.com/playwright/python:${PLAYWRIGHT_VERSION}

# ----- env -----
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ----- workdir -----
WORKDIR /app

# ----- python deps -----
# Copy requirements first so the long pip-install layer is cached as
# long as requirements.txt doesn't change.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ----- app code -----
# Copy only what the API needs at runtime. _test_* and _debug_* helpers
# are explicitly excluded via .dockerignore.
COPY scrap.py api.py serper.py ./

# ----- ports -----
EXPOSE 8000

# ----- healthcheck -----
# api.py exposes GET /healthz. We hit it from inside the container so
# orchestrators can detect a hung uvicorn worker.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz', timeout=3).status==200 else 1)"

# ----- entrypoint -----
# Single worker because:
#   1. Each /scrape request runs Playwright with N parallel tabs and
#      holds ~500MB-1GB of RAM. Multiple workers multiply that.
#   2. The contextvars-based job isolation in scrap.py is per-process —
#      so one worker per container is the cleanest unit of scale.
#   3. Horizontal-scale by running multiple containers behind a load
#      balancer; don't try to scale within a container.
#
# --timeout-keep-alive 43200 = 12 hours. Comfortable headroom over the
# longest UAE-bank scrape we've benchmarked (U by Emaar ≈ 50 min on
# grok-fast). Pre-grok-fast / pre-A1-A4-fixes runs hit ~7 hours; 12 h
# absorbs any future regression without needing a redeploy.
CMD ["uvicorn", "api:app", \
     "--host",                "0.0.0.0", \
     "--port",                "8000", \
     "--workers",             "1", \
     "--timeout-keep-alive",  "43200", \
     "--log-level",           "info"]
