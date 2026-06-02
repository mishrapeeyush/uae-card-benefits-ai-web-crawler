ARG PYTHON_VERSION=3.12-slim-bookworm
FROM python:${PYTHON_VERSION}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

# Base runtime utilities + ca-certs (curl is handy for in-container
# debugging; remove the line if you want another ~10 MB shaved off).
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Python deps first — cached as long as requirements.txt doesn't change.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


RUN playwright install --with-deps chromium && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# App code — copied last so changes don't bust the previous layers.
COPY scrap.py api.py serper.py ./

EXPOSE 8000

# /healthz comes from api.py
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz', timeout=3).status==200 else 1)"

# Single worker — Playwright with parallel tabs already saturates one
# process; multiple workers would multiply RAM. Scale horizontally with
# more containers instead.
#
# --timeout-keep-alive 43200 = 12 h. Long enough for the biggest UAE-bank
# scrape with comfortable headroom.
CMD ["uvicorn", "api:app", \
     "--host",                "0.0.0.0", \
     "--port",                "8000", \
     "--workers",             "1", \
     "--timeout-keep-alive",  "43200", \
     "--log-level",           "info"]
