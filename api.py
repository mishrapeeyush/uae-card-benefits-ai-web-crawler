"""
FastAPI wrapper around scrap.run_scrape().

POST /scrape — long-running (4-5 hours per URL). Each request gets its own
temp output directory so concurrent jobs don't collide on output.json /
urls_leaf.json / etc. Returns the hydrated Benefits records inline.

GET /healthz — liveness check.

Run:
    # 21600 = 6 hours of keep-alive timeout (must outlive the slowest scrape)
    uvicorn api:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 21600

Client-side: set request timeout to at least 6 hours (e.g.
http.Client{Timeout: 6*time.Hour}).
"""
from __future__ import annotations

import asyncio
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
    version="1.0.0",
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

    # Lifecycle
    keep_artifacts: bool = Field(False,
                                 description="If true, leave the per-job temp dir on disk "
                                             "(its path is returned in stats.output_dir). "
                                             "Default: delete after returning.")


class ScrapeResponse(BaseModel):
    benefits: list[dict]
    stats: dict
    job_id: str


# --------------------------- endpoints ------------------------------------

@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "service": "card-benefits-scraper"}


@app.post("/scrape", response_model=ScrapeResponse)
async def scrape(req: ScrapeRequest) -> Any:
    """
    Run a single end-to-end scrape and return Benefits-shaped records.

    Each request:
      • gets its own temp directory under /tmp/scrape-job-<uuid>/ for
        output.json, urls_leaf.json, urls_branch.json, run.log
      • runs concurrently with other in-flight requests (isolated state
        via contextvars in scrap.py)
      • takes 30 min – 6 hours depending on site size

    Returns: {benefits: [...], stats: {...}, job_id: "..."}.
    On exception: 500 with {detail, job_id, traceback}.
    """
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    job_dir = Path(tempfile.gettempdir()) / f"scrape-{job_id}"

    seeds = [(req.url, req.card_name or "")]

    # Validate fanout_mode early — scrap.py would crash mid-run otherwise.
    if req.fanout_mode not in ("all_input", "crawl_set"):
        raise HTTPException(status_code=400,
                            detail=f"fanout_mode must be 'all_input' or 'crawl_set', "
                                   f"got {req.fanout_mode!r}")

    # Optional per-job CONFIG override. We can't safely mutate the global
    # CONFIG dict from a parallel request; max_pagination is a soft knob
    # so we leave it on the global default for now and document this.
    if req.max_pagination is not None and req.max_pagination != scrap.CONFIG["max_pagination_pages"]:
        # Best-effort warning, not an error — the global value still applies.
        pass

    # Hydration options — passed straight through to the Hydrator so each
    # record is written to output.json in the final Benefits-shaped format
    # (merchant_image_url, benefits_url, card_id, bank_id, timestamps, …).
    # No separate post-hydration pass.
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


# --------------------------- dev runner -----------------------------------

if __name__ == "__main__":
    import uvicorn
    # The keep-alive timeout has to outlive the longest expected scrape.
    # 21600s = 6 hours. Bump higher if your sites need it.
    uvicorn.run(
        "api:app",
        host="0.0.0.0",
        port=8000,
        timeout_keep_alive=21600,
        timeout_graceful_shutdown=60,
    )
