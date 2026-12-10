"""
IgrisPay v3 Spec Agent
Decomposes a plain-English job description into structured acceptance criteria
with basis-point weights summing to 10000 and computes a deterministic SHA-256 task_spec_hash.
"""

import argparse
import hashlib
import json
import re
from typing import Any, Dict, List


def decompose_job_spec(description: str) -> Dict[str, Any]:
    """
    Decomposes a plain-English job description into structured acceptance criteria
    whose weights sum to exactly 10000 bps.
    """
    raw_lines = [
        line.strip(" -*\t")
        for line in re.split(r"[\n.;]+", description.strip())
        if line.strip(" -*\t")
    ]
    if not raw_lines:
        raw_lines = ["Deliverable matches agreed functional and quality requirements"]

    count = len(raw_lines)
    base_weight = 10_000 // count
    remainder = 10_000 - (base_weight * count)

    criteria: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_lines):
        weight = base_weight + (1 if idx < remainder else 0)
        criteria.append(
            {
                "id": f"CRIT-{idx + 1:02d}",
                "description": item,
                "weight_bps": weight,
                "required": True,
            }
        )

    canonical = json.dumps(
        {"version": "3.0", "criteria": criteria},
        sort_keys=True,
        separators=(",", ":"),
    )
    spec_hash_hex = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return {
        "version": "3.0",
        "total_bps": sum(c["weight_bps"] for c in criteria),
        "task_spec_hash": spec_hash_hex,
        "criteria": criteria,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="IgrisPay v3 Spec Agent")
    parser.add_argument("--spec", required=True, help="Plain-English job description")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    result = decompose_job_spec(args.spec)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Task Spec Hash: {result['task_spec_hash']}")
        print(f"Total Weight:   {result['total_bps']} bps")
        for c in result["criteria"]:
            print(f"  - [{c['id']}] ({c['weight_bps']} bps): {c['description']}")


if __name__ == "__main__":
    main()
