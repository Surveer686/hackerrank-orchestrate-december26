"""Score a generated sample run against the worked plans in dataset/sample_output.csv.

Usage:
    python code/main.py --set sample
    python code/evaluation/compare_samples.py [code/runs/sample_output.csv] [--verbose]

Per case it reports:
  alloc_exact   allocations match exactly as (ad, scope, amount) sets
  alloc_f1      F1 over funded (ad, scope) pairs
  unalloc_ok    unallocated budget within $0.01
  metric_acc    share of expected (ad, scope) metric rows whose primary value,
                secondary value and meets_limit all match
  cmp_ok        analyzed comparison IDs match and the proposed-test count matches
  evid_recall   share of expected evidence source_ids that were cited
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402


def _load(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    out = {}
    for r in rows:
        rec = dict(r)
        for k in config.OUTPUT_COLUMNS:
            if k.endswith("_json"):
                try:
                    rec[k] = json.loads(r[k] or "[]")
                except json.JSONDecodeError:
                    rec[k] = []
        out[r["case_id"]] = rec
    return out


def _num_eq(a, b, tol=0.011) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def _key(entry) -> tuple:
    return (entry.get("ad_variant_id"), (entry.get("scope") or {}).get("scope_id"))


def score_case(exp: dict, got: dict | None) -> dict:
    if got is None:
        return {"missing": True}
    e_alloc = {(*_key(a), round(float(a["allocation_usd"]), 2)) for a in exp["allocations_json"]}
    g_alloc = {(*_key(a), round(float(a.get("allocation_usd", 0)), 2)) for a in got["allocations_json"]}
    e_pairs = {k[:2] for k in e_alloc}
    g_pairs = {k[:2] for k in g_alloc}
    tp = len(e_pairs & g_pairs)
    if not e_pairs and not g_pairs:
        f1 = 1.0
    else:
        prec = tp / len(g_pairs) if g_pairs else 0.0
        rec = tp / len(e_pairs) if e_pairs else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0

    unalloc_ok = _num_eq(exp["unallocated_budget_usd"], got["unallocated_budget_usd"])

    g_metrics = {_key(m): m for m in got["decision_metrics_json"]}
    hits = 0
    for m in exp["decision_metrics_json"]:
        g = g_metrics.get(_key(m))
        if not g:
            continue
        ep, gp = m.get("primary", {}), g.get("primary", {})
        es, gs = m.get("secondary", {}), g.get("secondary", {})
        if (
            _num_eq(ep.get("value"), gp.get("value"))
            and _num_eq(es.get("value"), gs.get("value"))
            and es.get("meets_limit") == gs.get("meets_limit")
        ):
            hits += 1
    n_metrics = len(exp["decision_metrics_json"])
    metric_acc = hits / n_metrics if n_metrics else 1.0

    def _cmp_sig(rec):
        analyzed = sorted(c.get("comparison_id") or "" for c in rec["comparisons_json"] if c.get("status") == "analyzed")
        proposed = sum(1 for c in rec["comparisons_json"] if c.get("status") == "proposed")
        return analyzed, proposed

    cmp_ok = _cmp_sig(exp) == _cmp_sig(got)

    e_src = {e["source_id"] for e in exp["evidence_refs_json"]}
    g_src = {e.get("source_id") for e in got["evidence_refs_json"]}
    evid_recall = len(e_src & g_src) / len(e_src) if e_src else 1.0

    return {
        "alloc_exact": e_alloc == g_alloc,
        "alloc_f1": f1,
        "unalloc_ok": unalloc_ok,
        "metric_acc": metric_acc,
        "cmp_ok": cmp_ok,
        "evid_recall": evid_recall,
        "expected_alloc": sorted(e_alloc),
        "got_alloc": sorted(g_alloc),
    }


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("run", nargs="?", type=Path, default=config.RUNS_DIR / "sample_output.csv")
    p.add_argument("--expected", type=Path, default=config.SAMPLE_OUTPUT_CSV)
    p.add_argument("--verbose", "-v", action="store_true")
    args = p.parse_args()

    expected = _load(args.expected)
    got = _load(args.run)
    results = {cid: score_case(exp, got.get(cid)) for cid, exp in expected.items()}

    cols = ["alloc_exact", "alloc_f1", "unalloc_ok", "metric_acc", "cmp_ok", "evid_recall"]
    print(f"{'case':<10}" + "".join(f"{c:>13}" for c in cols))
    totals = {c: 0.0 for c in cols}
    for cid, r in results.items():
        if r.get("missing"):
            print(f"{cid:<10}  MISSING")
            continue
        print(f"{cid:<10}" + "".join(f"{float(r[c]):>13.2f}" for c in cols))
        if args.verbose and not r["alloc_exact"]:
            print(f"{'':<10}  expected {r['expected_alloc']}")
            print(f"{'':<10}  got      {r['got_alloc']}")
        for c in cols:
            totals[c] += float(r[c])
    n = len(results)
    print("-" * (10 + 13 * len(cols)))
    print(f"{'MEAN':<10}" + "".join(f"{totals[c] / n:>13.3f}" for c in cols))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
