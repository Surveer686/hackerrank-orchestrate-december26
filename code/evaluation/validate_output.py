"""Contract checks for a generated output CSV.

Usage: python code/evaluation/validate_output.py [output.csv] [--requests dataset/marketing_requests.csv]
Exit code 0 when every check passes.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402


def validate(output_path: Path, requests_path: Path) -> list[str]:
    errors: list[str] = []
    raw = output_path.read_bytes()
    if b"\r\n" in raw:
        errors.append("file uses CRLF line endings; LF required")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"not UTF-8: {exc}"]

    rows = list(csv.reader(text.splitlines(keepends=True)))
    if not rows or rows[0] != config.OUTPUT_COLUMNS:
        errors.append(f"header mismatch: {rows[0] if rows else None}")
        return errors

    with open(requests_path, encoding="utf-8", newline="") as f:
        requests = {r["case_id"]: r for r in csv.DictReader(f)}

    seen: set[str] = set()
    for i, row in enumerate(rows[1:], start=2):
        if len(row) != len(config.OUTPUT_COLUMNS):
            errors.append(f"line {i}: {len(row)} fields")
            continue
        rec = dict(zip(config.OUTPUT_COLUMNS, row))
        cid = rec["case_id"]
        if cid in seen:
            errors.append(f"{cid}: duplicate case_id")
        seen.add(cid)
        if cid not in requests:
            errors.append(f"{cid}: not in requests file")
            continue
        parsed = {}
        for col in config.OUTPUT_COLUMNS:
            if not col.endswith("_json"):
                continue
            cell = rec[col]
            if "\n" in cell:
                errors.append(f"{cid}.{col}: JSON spans multiple lines")
            try:
                val = json.loads(cell)
            except json.JSONDecodeError as exc:
                errors.append(f"{cid}.{col}: invalid JSON ({exc})")
                continue
            if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
                errors.append(f"{cid}.{col}: not an array of objects")
                continue
            parsed[col] = val
        try:
            unalloc = float(rec["unallocated_budget_usd"])
        except ValueError:
            errors.append(f"{cid}: unallocated_budget_usd not numeric")
            continue
        if "allocations_json" in parsed:
            total = 0.0
            for a in parsed["allocations_json"]:
                if not {"ad_variant_id", "scope", "allocation_usd"} <= a.keys():
                    errors.append(f"{cid}: allocation missing fields {a}")
                    continue
                total += float(a["allocation_usd"])
            budget = float(requests[cid]["budget_usd"] or 0)
            if abs(budget - total - unalloc) > 0.01:
                errors.append(f"{cid}: budget {budget} != allocated {total} + unallocated {unalloc}")
            if unalloc < -0.01:
                errors.append(f"{cid}: negative unallocated budget")
        if not rec["rationale"].strip():
            errors.append(f"{cid}: empty rationale")

    missing = set(requests) - seen
    if missing:
        errors.append(f"{len(missing)} case_ids missing, e.g. {sorted(missing)[:5]}")
    return errors


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("output", nargs="?", type=Path, default=config.OUTPUT_CSV)
    p.add_argument("--requests", type=Path, default=config.REQUESTS_CSV)
    args = p.parse_args()
    errors = validate(args.output, args.requests)
    for e in errors[:200]:
        print("FAIL", e)
    print(f"{len(errors)} problem(s) in {args.output}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
