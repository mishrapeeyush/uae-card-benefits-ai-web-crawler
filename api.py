"""
FastAPI wrapper around scrap.run_scrape().

Two flows:

  Sync (legacy):
    POST /scrape — blocks until done; returns benefits inline. Long requests
    require a 6h client timeout AND a healthy LB / ingress that won't drop
    idle sockets. Kept for backwards compatibility only.

  Async (recommended for jobs > 5 min):
    POST   /scrape/jobs        — kicks off scrape, returns {job_id} immediately.
    GET    /scrape/jobs/{id}   — returns {status, benefits?, stats?, error?}.
    DELETE /scrape/jobs/{id}   — removes the job dir + state (and cancels if running).

  Job state lives as state.json in each per-job temp dir, so a client can
  fetch the result after disconnect/restart. The scrapper itself has no
  checkpoints, so if THIS pod restarts, any in-flight job is lost; on cold
  start we mark such jobs as failed so clients see a terminal state instead
  of waiting forever.

  GET /healthz — liveness check.

Run:
    # 21600s = 6h keep-alive (only needed for the legacy sync /scrape endpoint;
    # async clients can disconnect immediately after submit).
    uvicorn api:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 21600
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import scrap


app = FastAPI(
    title="Card-Benefits Scraper",
    description="LLM-guided web scraper that returns hydrated Benefits records.",
    version="1.1.0",
)


# --------------------------- request / response ---------------------------

class ScrapeRequest(BaseModel):
    # Required
    url: str = Field(..., description="Start URL to crawl.")
    card_id: str = Field(..., description="Mongo card_id to stamp on every output record.")
    bank_id: str = Field(..., description="Mongo bank_id to stamp on every output record.")

    # Optional — LLM context / filtering
    card_name: str = Field("", description="Human-readable card name used as LLM context.")
    card_filter: str = Field("", description="Case-insensitive substring; if set, only "
                                             "deals matching this card name are emitted.")
    query: str = Field("credit card benefits and offers",
                       description="Description of what to look for (steers the LLM).")

    # Optional — loyalty program context. When tier is set, the extractor
    # returns benefits applicable to that tier and lower tiers (inclusive
    # hierarchy), and skips strictly higher-tier benefits.
    program_name: str = Field("", description="Loyalty program name (e.g. 'U by Emaar'). "
                                              "Used as LLM context to disambiguate similarly-"
                                              "named cards on the same page.")
    tier: str = Field("", description="Tier within the loyalty program (e.g. 'Silver'). "
                                      "When set, returns benefits for this tier and any "
                                      "lower tiers (inclusive). Strictly higher-tier "
                                      "benefits are dropped.")

    # Optional — Benefits metadata
    scrape_type: str = Field("auto", description="Stamped on every output record.")
    valid_from:  int = Field(0, description="Epoch ms; stamped on every output record.")
    valid_until: int = Field(0, description="Epoch ms; stamped on every output record.")

    # Optional — crawl tuning
    max_iterations: int = Field(3, ge=1, le=10, description="BFS iterations cap.")
    max_pagination: Optional[int] = Field(None, description="Per-page pagination cap.")
    fanout_mode: str = Field("all_input",
                             description="'all_input' or 'crawl_set' — how to tag "
                                         "deals whose page doesn't name a card.")
    headless: bool = Field(True, description="Run browser headless (set false to debug).")

    # Optional — Serper enrichment (geo + missing merchant image)
    enrich_serper: bool = Field(True,
                                description="Run post-hydration Serper enrichment "
                                            "(Places for lat/long, Images for missing "
                                            "merchant_image_url). Requires SERPER_API_KEY "
                                            "env var or serper_api_key on this request.")
    serper_api_key: str = Field("",
                                description="Per-request override for the Serper API key. "
                                            "If empty, falls back to SERPER_API_KEY env var. "
                                            "If neither is set, enrichment is silently skipped.")

    # Lifecycle (applies to the legacy sync /scrape endpoint only).
    # The async /scrape/jobs flow always keeps artifacts until DELETE is called.
    keep_artifacts: bool = Field(False,
                                 description="Sync endpoint only. If true, leave the per-job "
                                             "temp dir on disk (its path is returned in "
                                             "stats.output_dir). Ignored by /scrape/jobs.")


class ScrapeResponse(BaseModel):
    benefits: list[dict]
    stats: dict
    job_id: str


class JobSubmitResponse(BaseModel):
    job_id: str
    status: str  # always "running" on submit


class JobStatusResponse(BaseModel):
    job_id: str
    status: str  # "running" | "done" | "failed"
    created_at: float
    updated_at: float
    benefits: Optional[list[dict]] = None
    stats: Optional[dict] = None
    error: Optional[str] = None
    traceback: Optional[str] = None


class JobSummary(BaseModel):
    job_id: str
    status: str  # "running" | "done" | "failed"
    created_at: float
    updated_at: float
    in_memory: bool  # True if the asyncio task is still tracked this process


class JobListResponse(BaseModel):
    total: int
    counts: dict[str, int]  # status -> count, e.g. {"running": 1, "done": 3}
    jobs: list[JobSummary]


# --------------------------- job state on disk ----------------------------
#
# Truth lives on disk so a GET after pod restart still finds the result
# (provided the job had reached a terminal state before the restart).
# _RUNNING_TASKS is process-local and used only for cancellation on DELETE.

JOB_PREFIX = "scrape-"
STATE_FILE = "state.json"

_RUNNING_TASKS: dict[str, asyncio.Task] = {}


def _job_dir(job_id: str) -> Path:
    return Path(tempfile.gettempdir()) / f"{JOB_PREFIX}{job_id}"


def _state_path(job_id: str) -> Path:
    return _job_dir(job_id) / STATE_FILE


def _write_state(job_id: str, state: dict) -> None:
    p = _state_path(job_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = time.time()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, p)  # atomic rename on POSIX


def _read_state(job_id: str) -> Optional[dict]:
    p = _state_path(job_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _list_jobs() -> list[dict]:
    """Enumerate every job on disk by scanning /tmp for job dirs.

    This is the source of truth for cleanup — it sees terminal jobs left
    behind by past requests, not just the ones running in this process.
    """
    tmp = Path(tempfile.gettempdir())
    out: list[dict] = []
    if not tmp.exists():
        return out
    for d in sorted(tmp.glob(f"{JOB_PREFIX}*")):
        if not d.is_dir():
            continue
        job_id = d.name[len(JOB_PREFIX):]
        st = _read_state(job_id)
        if st is None:
            # Dir exists but no/unreadable state.json — surface it anyway so
            # cleanup tooling knows it's there.
            st = {"job_id": job_id, "status": "unknown",
                  "created_at": 0.0, "updated_at": 0.0}
        st["in_memory"] = job_id in _RUNNING_TASKS
        out.append(st)
    return out


def _mark_orphans_failed() -> int:
    """Any state.json still in 'running' on cold start is from a dead process."""
    tmp = Path(tempfile.gettempdir())
    n = 0
    if not tmp.exists():
        return 0
    for d in tmp.glob(f"{JOB_PREFIX}*"):
        if not d.is_dir():
            continue
        job_id = d.name[len(JOB_PREFIX):]
        st = _read_state(job_id)
        if st and st.get("status") == "running":
            st["status"] = "failed"
            st["error"] = "scrapper process restarted before job completed"
            _write_state(job_id, st)
            n += 1
    return n


# --------------------------- background job runner ------------------------

async def _run_job(job_id: str, req: ScrapeRequest, created_at: float) -> None:
    """Wrap run_scrape; persist terminal state. Never raises."""
    job_dir = _job_dir(job_id)
    seeds = [(req.url, req.card_name or "")]
    hydration_opts = dict(
        card_id=req.card_id,
        bank_id=req.bank_id,
        scrape_type=req.scrape_type,
        valid_from=req.valid_from,
        valid_until=req.valid_until,
        now_ms=int(time.time() * 1000),
    )
    t0 = time.time()
    try:
        benefits, stats = await scrap.run_scrape(
            seeds=seeds,
            query=req.query,
            output_dir=str(job_dir),
            max_iterations=req.max_iterations,
            fanout_mode=req.fanout_mode,
            card_filter=req.card_filter,
            program_name=req.program_name,
            tier=req.tier,
            hydration_opts=hydration_opts,
            enrich_serper=req.enrich_serper,
            serper_api_key=req.serper_api_key,
            headless=req.headless,
        )
        stats["wall_seconds"] = round(time.time() - t0, 1)
        stats["benefits_count"] = len(benefits)
        stats["job_id"] = job_id

        _write_state(job_id, {
            "job_id": job_id,
            "status": "done",
            "created_at": created_at,
            "benefits": benefits,
            "stats": stats,
        })
    except asyncio.CancelledError:
        _write_state(job_id, {
            "job_id": job_id,
            "status": "failed",
            "created_at": created_at,
            "error": "job cancelled",
        })
        raise
    except Exception as e:
        _write_state(job_id, {
            "job_id": job_id,
            "status": "failed",
            "created_at": created_at,
            "error": str(e),
            "traceback": traceback.format_exc(),
        })
    finally:
        _RUNNING_TASKS.pop(job_id, None)


# --------------------------- endpoints ------------------------------------

@app.on_event("startup")
async def _on_startup() -> None:
    n = _mark_orphans_failed()
    if n:
        print(f"[startup] marked {n} orphan job(s) as failed")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "service": "card-benefits-scraper"}


@app.post("/scrape", response_model=ScrapeResponse)
async def scrape(req: ScrapeRequest) -> Any:
    """
    LEGACY synchronous endpoint. Blocks 30 min – 6h. Prefer /scrape/jobs.

    Each request gets its own temp directory under /tmp/scrape-job-<uuid>/.
    On success: returns {benefits, stats, job_id}.
    On exception: 500 with {detail, job_id, traceback}.
    """
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    job_dir = _job_dir(job_id)

    seeds = [(req.url, req.card_name or "")]

    if req.fanout_mode not in ("all_input", "crawl_set"):
        raise HTTPException(status_code=400,
                            detail=f"fanout_mode must be 'all_input' or 'crawl_set', "
                                   f"got {req.fanout_mode!r}")

    if req.max_pagination is not None and req.max_pagination != scrap.CONFIG["max_pagination_pages"]:
        pass

    hydration_opts = dict(
        card_id     = req.card_id,
        bank_id     = req.bank_id,
        scrape_type = req.scrape_type,
        valid_from  = req.valid_from,
        valid_until = req.valid_until,
        now_ms      = int(time.time() * 1000),
    )

    t0 = time.time()
    try:
        benefits, stats = await scrap.run_scrape(
            seeds          = seeds,
            query          = req.query,
            output_dir     = str(job_dir),
            max_iterations = req.max_iterations,
            fanout_mode    = req.fanout_mode,
            card_filter    = req.card_filter,
            program_name   = req.program_name,
            tier           = req.tier,
            hydration_opts = hydration_opts,
            enrich_serper  = req.enrich_serper,
            serper_api_key = req.serper_api_key,
            headless       = req.headless,
        )

        stats["wall_seconds"] = round(time.time() - t0, 1)
        stats["benefits_count"] = len(benefits)
        stats["job_id"] = job_id

        return ScrapeResponse(benefits=benefits, stats=stats, job_id=job_id)

    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={
                "detail": str(e),
                "job_id": job_id,
                "output_dir": str(job_dir),
                "traceback": traceback.format_exc(),
            },
        )
    finally:
        if not req.keep_artifacts and job_dir.exists():
            try:
                shutil.rmtree(job_dir, ignore_errors=True)
            except Exception:
                pass


@app.post("/scrape/jobs", response_model=JobSubmitResponse, status_code=202)
async def submit_scrape_job(req: ScrapeRequest) -> JobSubmitResponse:
    """
    Async submit. Kicks off the scrape in the background and returns
    {job_id} immediately. Poll GET /scrape/jobs/{job_id} for status/result.
    Call DELETE /scrape/jobs/{job_id} when done to free disk.
    """
    if req.fanout_mode not in ("all_input", "crawl_set"):
        raise HTTPException(status_code=400,
                            detail=f"fanout_mode must be 'all_input' or 'crawl_set', "
                                   f"got {req.fanout_mode!r}")

    job_id = f"job-{uuid.uuid4().hex[:12]}"
    _job_dir(job_id).mkdir(parents=True, exist_ok=True)

    now = time.time()
    _write_state(job_id, {
        "job_id": job_id,
        "status": "running",
        "created_at": now,
    })

    task = asyncio.create_task(_run_job(job_id, req, now))
    _RUNNING_TASKS[job_id] = task
    return JobSubmitResponse(job_id=job_id, status="running")


@app.get("/scrape/jobs", response_model=JobListResponse)
async def list_scrape_jobs() -> JobListResponse:
    """
    List every job currently on disk (running + terminal), with a count
    per status. Use this for container cleanup: anything with a terminal
    status ('done'/'failed') is safe to DELETE to reclaim /tmp space.
    """
    jobs = _list_jobs()
    counts: dict[str, int] = {}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1
    return JobListResponse(
        total=len(jobs),
        counts=counts,
        jobs=[JobSummary(
            job_id=j["job_id"],
            status=j["status"],
            created_at=j.get("created_at", 0.0),
            updated_at=j.get("updated_at", 0.0),
            in_memory=j.get("in_memory", False),
        ) for j in jobs],
    )


@app.get("/scrape/jobs/{job_id}", response_model=JobStatusResponse)
async def get_scrape_job(job_id: str) -> JobStatusResponse:
    """
    Return current job status. Terminal states ('done', 'failed') survive
    pod restarts; 'running' jobs lost to a restart are reconciled to
    'failed' on startup.
    """
    st = _read_state(job_id)
    if st is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    return JobStatusResponse(**st)


@app.delete("/scrape/jobs/{job_id}", status_code=204)
async def delete_scrape_job(job_id: str) -> None:
    """
    Cancel (if still running) and remove the job's temp dir + state.
    Idempotent: returns 204 even if the job is already gone.
    """
    task = _RUNNING_TASKS.pop(job_id, None)
    if task is not None and not task.done():
        task.cancel()
    d = _job_dir(job_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


# --------------------------- dev runner -----------------------------------

if __name__ == "__main__":
    import uvicorn
    # The keep-alive timeout has to outlive the longest expected scrape on
    # the legacy sync endpoint. Async clients can disconnect immediately.
    # 21600s = 6h. Bump higher if your sites need it.
    uvicorn.run(
        "api:app",
        host="0.0.0.0",
        port=8000,
        timeout_keep_alive=21600,
        timeout_graceful_shutdown=60,
    )
