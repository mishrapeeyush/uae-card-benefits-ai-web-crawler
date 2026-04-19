"""
validate.py — optional post-processor for deals_output.json

- Ensures every record has ALL schema keys (fills missing with safe defaults)
- Flags records with empty required fields
- Dedupes by source_url
- Writes a cleaned file: deals_output.clean.json

Run:
    python validate.py
"""

import json
import sys
from pathlib import Path

SCHEMA_KEYS = [
    "title", "merchant_name", "benefit_type", "category", "value",
    "location", "description", "terms", "source_url", "benefit_url",
    "image_url", "needs_geocoding", "is_chain",
    "benefit_latitude", "benefit_longitude",
]

ALLOWED_BENEFIT_TYPES = {
    "discount", "cashback", "points", "miles", "lounge_access",
    "complimentary", "insurance", "fee_waiver", "installment", "other",
}
ALLOWED_CATEGORIES = {"flights", "hotels", "food", "fuel", "fashion", "others"}

DEFAULTS = {
    "title": "", "merchant_name": "", "benefit_type": "other",
    "category": "others", "value": "", "location": "UAE",
    "description": "", "terms": "", "source_url": "",
    "benefit_url": "", "image_url": "",
    "needs_geocoding": True, "is_chain": False,
    "benefit_latitude": 0, "benefit_longitude": 0,
}

def normalize(rec: dict) -> dict:
    out = {k: rec.get(k, DEFAULTS[k]) for k in SCHEMA_KEYS}
    if out["benefit_type"] not in ALLOWED_BENEFIT_TYPES:
        out["benefit_type"] = "other"
    if out["category"] not in ALLOWED_CATEGORIES:
        out["category"] = "others"
    # Trim obvious whitespace
    for k in ("title", "merchant_name", "value", "description",
              "terms", "location"):
        if isinstance(out[k], str):
            out[k] = out[k].strip()
    # Enforce title length
    words = out["title"].split()
    if len(words) > 8:
        out["title"] = " ".join(words[:8])
    return out

def main():
    src = Path("deals_output.json")
    if not src.exists():
        print("deals_output.json not found. Run scraper.py first.", file=sys.stderr)
        sys.exit(1)
    data = json.loads(src.read_text(encoding="utf-8"))
    seen = set()
    clean = []
    bad = []
    for rec in data:
        n = normalize(rec)
        url = n["source_url"]
        if not url:
            bad.append(("no source_url", n))
            continue
        if url in seen:
            continue
        seen.add(url)
        missing = [k for k in ("title", "merchant_name", "description")
                   if not n.get(k)]
        if missing:
            bad.append((f"missing {missing}", n))
        clean.append(n)
    out = Path("deals_output.clean.json")
    out.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Input records:  {len(data)}")
    print(f"Clean records:  {len(clean)}")
    print(f"Records with missing fields (still included): {len(bad)}")
    print(f"Wrote: {out}")

if __name__ == "__main__":
    main()