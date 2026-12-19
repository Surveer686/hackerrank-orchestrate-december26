"""The evaluator must catch planted mistakes, not just pass good plans.

Run: python -m unittest discover -s code/tests -v
"""
from __future__ import annotations

import os
os.environ["CAMPAIGN_AGENT_OFFLINE"] = "1"  # tests never call the model
import copy
import csv
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evaluation"))

from agent import config  # noqa: E402
from agent.data import load_dataset  # noqa: E402
from agent.io import plan_to_row  # noqa: E402
from agent.pipeline import plan_case  # noqa: E402
import main as evaluator  # noqa: E402

REQS = {r["case_id"]: r for r in csv.DictReader(open(config.SAMPLE_REQUESTS_CSV, encoding="utf-8"))}
DS = load_dataset()
evaluator._index_dates(DS)


def _run(cid, mutate=None, trace_mutate=None):
    req = REQS[cid]
    row = plan_to_row(plan_case(req, write_trace=True))
    trace = json.loads((config.TRACES_DIR / f"{cid}.json").read_text(encoding="utf-8"))
    row = copy.deepcopy(row)
    if mutate:
        mutate(row)
    if trace_mutate:
        trace_mutate(trace)
    return evaluator.evaluate_case(DS, req, row, trace)


def _set_allocs(row, fn):
    a = json.loads(row["allocations_json"])
    fn(a)
    row["allocations_json"] = json.dumps(a)


class TestEvaluatorCatchesMistakes(unittest.TestCase):
    def test_good_plan_passes(self):
        self.assertEqual(_run("case_01").verdict, "PASS")

    def test_over_budget(self):
        c = _run("case_01", lambda r: _set_allocs(r, lambda a: a[0].update(allocation_usd=a[0]["allocation_usd"] + 500)))
        self.assertEqual(c.results["D1"][0], "fail")
        self.assertEqual(c.verdict, "FAIL")

    def test_ineligible_scope(self):
        req = REQS["case_01"]
        bad = next(s["scope_id"] for s in DS.scopes.values() if s["case_id"] != req["case_id"])  # another case's scope
        c = _run("case_01", lambda r: _set_allocs(r, lambda a: a[0]["scope"].update(scope_id=bad)))
        self.assertEqual(c.results["D2"][0], "fail")

    def test_future_citation(self):
        req = REQS["case_01"]
        late = next(r["report_id"] for rows in DS.outcomes_by_delivery.values() for r in rows
                    if r["reported_on"] > req["as_of"])

        def add(row):
            refs = json.loads(row["evidence_refs_json"]) + [{"source_id": late, "detail": "x"}]
            row["evidence_refs_json"] = json.dumps(refs)
        self.assertEqual(_run("case_01", add).results["E2"][0], "fail")

    def test_wrong_metric(self):
        funded = json.loads(plan_to_row(plan_case(REQS["case_01"], write_trace=False))["allocations_json"])
        key = (funded[0]["ad_variant_id"], funded[0]["scope"]["scope_id"])

        def bump_funded(t):
            for m in t["metrics"]:
                if (m["ad_variant_id"], m["scope"]["scope_id"]) == key:
                    m["primary"]["value"] = 1.23
        self.assertEqual(_run("case_01", trace_mutate=bump_funded).results["R1"][0], "fail")

    def test_test_cost_mismatch(self):
        def flip(row):
            comps = json.loads(row["comparisons_json"])
            for c in comps:
                if c.get("status") == "proposed" and "fits_budget" in c:
                    c["fits_budget"] = not c["fits_budget"]
            row["comparisons_json"] = json.dumps(comps)
        self.assertEqual(_run("case_636", flip).results["R3"][0], "fail")

    def test_bad_video_time(self):
        def bad(row):
            recs = json.loads(row["creative_recommendations_json"])
            recs[0]["reference"] = "00:45–00:50"
            row["creative_recommendations_json"] = json.dumps(recs)
        self.assertEqual(_run("case_34", bad).results["R4"][0], "fail")


if __name__ == "__main__":
    unittest.main()
