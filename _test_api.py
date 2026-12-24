"""
Fast tests for the API + hydration without doing a real 5-hour scrape.

  T1. hydrate_to_benefits maps every raw field to its Benefits-struct
      counterpart (matching the Go BSON tags in the user's struct).
  T2. POST /scrape returns {benefits, stats, job_id} when run_scrape is
      stubbed.
  T3. Two concurrent /scrape calls do NOT clobber each other's
      output_dir / stats (verifies the contextvars isolation).
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

# Need a fake key so xai() init doesn't blow up at import time.
os.environ.setdefault("XAI_API_KEY", "test-stub")

sys.path.insert(0, ".")
import scrap
from fastapi.testclient import TestClient
import api


# ---------- T1: hydration field mapping ----------
def test_hydrate_to_benefits():
    raw = [{
        "card_name":         "Solitaire",
        "title":             "Dine Free",
        "merchant_name":     "Carluccio's",
        "benefit_type":      "complimentary",
        "category":          "food",
        "value":             "FREE",
        "location":          "Dubai",
        "description":       "Dine free with Mashreq Vantage points.",
        "terms":             "Min spend AED 200.",
        "source_url":        "https://www.mashreq.com/en/uae/neo/offers/",
        "benefit_url":       "https://www.mashreq.com/en/uae/neo/offer-details?offer={X}",
        "image_url":         "https://logos/carluccio.png",
        "needs_geocoding":   True,     # should be dropped
        "is_chain":          True,     # should be dropped
        "benefit_latitude":  25.0,
        "benefit_longitude": 55.0,
    }]
    out = scrap.hydrate_to_benefits(
        raw,
        card_id="card-xyz",
        bank_id="bank-mashreq",
        scrape_type="auto",
        valid_from=1700_000_000_000,
        valid_until=1799_999_999_999,
        now_ms=1750_000_000_000,
    )
    assert len(out) == 1
    rec = out[0]

    # Every Benefits field present and mapped correctly
    expected = {
        "card_id":            "card-xyz",
        "title":              "Dine Free",
        "merchant":           "Carluccio's",
        "merchant_image_url": "https://logos/carluccio.png",
        "benefit_type":       "complimentary",
        "category":           "food",
        "value":              "FREE",
        "bank_id":            "bank-mashreq",
        "location":           "Dubai",
        "source_url":         "https://www.mashreq.com/en/uae/neo/offers/",
        "benefits_url":       "https://www.mashreq.com/en/uae/neo/offer-details?offer={X}",
        "description":        "Dine free with Mashreq Vantage points.",
        "terms":              "Min spend AED 200.",
        "scrape_type":        "auto",
        "benefit_latitude":   25.0,
        "benefit_longitude":  55.0,
        "valid_from":         1700_000_000_000,
        "valid_until":        1799_999_999_999,
        "created_at":         1750_000_000_000,
        "updated_at":         1750_000_000_000,
    }
    for k, v in expected.items():
        assert rec[k] == v, f"field {k!r}: expected {v!r}, got {rec[k]!r}"

    # Extra crawler fields should NOT leak into the Benefits payload
    for stray in ("card_name", "merchant_name", "image_url",
                  "needs_geocoding", "is_chain", "benefit_url"):
        assert stray not in rec, f"unexpected field {stray!r} in Benefits output"

    # benefits_url falls back to source_url when benefit_url is empty
    raw[0]["benefit_url"] = ""
    out2 = scrap.hydrate_to_benefits(
        raw, card_id="x", bank_id="y", now_ms=0)
    assert out2[0]["benefits_url"] == raw[0]["source_url"]

    print("T1 ✓ hydrate_to_benefits maps every field correctly")


# ---------- T2: API contract ----------
async def _fake_run_scrape(*, seeds, query, output_dir, **kwargs):
    """Stub: pretend we scraped, return a couple of records and stats."""
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    records, stats = (
        [
            {"card_name": "Solitaire", "title": "Offer A",
             "merchant_name": "Carluccio's", "value": "25% off",
             "source_url": seeds[0][0], "benefit_url": seeds[0][0],
             "image_url": "https://x/a.png", "description": "first",
             "category": "food", "benefit_type": "discount"},
            {"card_name": "Solitaire", "title": "Offer B",
             "merchant_name": "Nando's", "value": "AED 50 cashback",
             "source_url": seeds[0][0], "benefit_url": seeds[0][0],
             "image_url": "https://x/b.png", "description": "second",
             "category": "food", "benefit_type": "cashback"},
        ],
        {"router_calls": 1, "extractor_calls": 2,
         "in_tokens": 100, "out_tokens": 50,
         "elapsed_seconds": 0.1, "records": 2,
         "output_dir": output_dir,
         "cost_estimate_usd": {"low": 0.0, "high": 0.0}},
    )
    return scrap.hydrate_to_benefits(records, **kwargs["hydration_opts"]), stats


def test_api_contract(monkeypatch):
    monkeypatch.setattr(api.scrap, "run_scrape", _fake_run_scrape)
    client = TestClient(api.app)

    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    payload = {
        "url": "https://example.com/offers",
        "card_id": "card-1",
        "bank_id": "bank-1",
        "card_name": "Solitaire",
        "valid_from": 1700_000_000_000,
        "valid_until": 1799_999_999_999,
    }
    r = client.post("/scrape", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()

    assert set(body.keys()) >= {"benefits", "stats", "job_id"}
    assert body["job_id"].startswith("job-")
    assert len(body["benefits"]) == 2

    # Benefits records have the right shape
    for b in body["benefits"]:
        assert b["card_id"] == "card-1"
        assert b["bank_id"] == "bank-1"
        assert b["valid_from"] == 1700_000_000_000
        assert b["valid_until"] == 1799_999_999_999
        assert "merchant" in b and "merchant_name" not in b
        assert "benefits_url" in b
        assert b["scrape_type"] == "auto"
        assert isinstance(b["created_at"], int)
        assert isinstance(b["updated_at"], int)

    # Stats include LLM accounting and job_id
    assert body["stats"]["benefits_count"] == 2
    assert body["stats"]["job_id"] == body["job_id"]
    print(f"T2 ✓ /scrape returned {len(body['benefits'])} benefits, "
          f"job_id={body['job_id']}")


# ---------- T3: parallel jobs don't collide ----------
async def _parallel_probe(job_label, sleep_s):
    """A run_scrape stand-in that asserts its context-var bindings stay
    isolated even when another coroutine is interleaved."""
    out_dir = Path(tempfile.mkdtemp(prefix=f"par-{job_label}-"))
    scrap._output_dir_var.set(str(out_dir))
    stats = {"router_calls": 0, "extractor_calls": 0,
             "in_tokens": 0, "out_tokens": 0,
             "label": job_label}
    scrap._llm_stats_var.set(stats)

    # Mutate stats, then sleep so the other job gets to run.
    scrap.get_llm_stats()["router_calls"] += 5
    await asyncio.sleep(sleep_s)
    scrap.get_llm_stats()["extractor_calls"] += 7

    # After the await, our context vars should STILL point at our own dir
    # and stats — proving the bindings didn't leak across coroutines.
    seen_dir = scrap.get_output_dir()
    seen_stats = scrap.get_llm_stats()
    return job_label, str(seen_dir), seen_stats


async def test_parallel_isolation():
    a, b = await asyncio.gather(
        _parallel_probe("A", 0.05),
        _parallel_probe("B", 0.02),
    )
    label_a, dir_a, stats_a = a
    label_b, dir_b, stats_b = b
    assert label_a == "A" and stats_a["label"] == "A"
    assert label_b == "B" and stats_b["label"] == "B"
    assert dir_a != dir_b
    assert stats_a is not stats_b
    assert stats_a["router_calls"] == 5 and stats_a["extractor_calls"] == 7
    assert stats_b["router_calls"] == 5 and stats_b["extractor_calls"] == 7
    print(f"T3 ✓ parallel coroutines kept disjoint output dirs + stats")


def main():
    print("Running API + hydration tests...\n")

    # T1
    test_hydrate_to_benefits()

    # T2 — TestClient doesn't take a monkeypatch fixture; do it manually
    class _MP:
        def __init__(self): self._restores = []
        def setattr(self, obj, name, val):
            self._restores.append((obj, name, getattr(obj, name)))
            setattr(obj, name, val)
        def restore(self):
            for obj, name, val in self._restores:
                setattr(obj, name, val)
    mp = _MP()
    try:
        test_api_contract(mp)
    finally:
        mp.restore()

    # T3
    asyncio.run(test_parallel_isolation())

    print("\nALL TESTS PASS ✅")


if __name__ == "__main__":
    main()
