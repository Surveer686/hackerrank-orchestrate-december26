"""Allocation tests: every worked sample, block bookings and budget/cap invariants.

Run: python -m unittest discover -s code/tests -v
"""
from __future__ import annotations

import os
os.environ["CAMPAIGN_AGENT_OFFLINE"] = "1"  # tests never call the model
import csv
import json
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.allocate import parse_question_rules  # noqa: E402
from agent.data import load_dataset  # noqa: E402
from agent.pipeline import plan_case  # noqa: E402
from agent.tools import Retrieval  # noqa: E402


def _read(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


SAMPLES = _read(config.SAMPLE_REQUESTS_CSV)
EXPECTED = _read(config.SAMPLE_OUTPUT_CSV)
SCORED = _read(config.REQUESTS_CSV)


def _alloc_set(allocs) -> set:
    return {(a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in allocs}


def _plan(req):
    return plan_case(req, write_trace=False)


class TestSamples(unittest.TestCase):
    def test_every_sample_allocation_matches(self):
        for cid, req in SAMPLES.items():
            with self.subTest(case=cid):
                plan = _plan(req)
                exp = EXPECTED[cid]
                self.assertEqual(_alloc_set(plan["allocations_json"]), _alloc_set(json.loads(exp["allocations_json"])))
                self.assertAlmostEqual(float(plan["unallocated_budget_usd"]), float(exp["unallocated_budget_usd"]), places=2)

    def test_case_12_net_value_ranked_per_dollar(self):
        plan = _plan(SAMPLES["case_12"])
        self.assertEqual(plan["allocations_json"][0]["scope"]["scope_id"], "scope_101")  # 329/61 > 343/73


class TestQuestionRules(unittest.TestCase):
    def test_min_outcomes(self):
        self.assertEqual(parse_question_rules(SCORED["case_43"])["min_outcomes"], 9)

    def test_question_contribution_values(self):
        rules = parse_question_rules(SCORED["case_36"])
        self.assertEqual(rules["value_per_outcome"], {"ad_09": 22.0, "ad_11": 25.0})

    def test_block_mode(self):
        self.assertTrue(parse_question_rules(SCORED["case_54"])["block_mode"])
        self.assertTrue(parse_question_rules(SCORED["case_59"])["block_mode"])
        self.assertFalse(parse_question_rules(SCORED["case_43"])["block_mode"])


class TestScoredCases(unittest.TestCase):
    def test_case_54_block_projection(self):
        # ad_41: floor(150 / 1453.08 * 108) = 11 beats ad_42: floor(71 / 1453.08 * 156) = 7
        plan = _plan(SCORED["case_54"])
        self.assertEqual(_alloc_set(plan["allocations_json"]), {("ad_41", "scope_336", 150)})
        self.assertEqual(plan["unallocated_budget_usd"], 10)
        proj = {m["ad_variant_id"]: m["projection"] for m in plan["decision_metrics_json"] if "projection" in m}
        self.assertEqual(proj["ad_41"]["projected_outcomes"], 11)
        self.assertEqual(proj["ad_42"]["projected_outcomes"], 7)

    def test_case_59_net_value_block_from_signed_terms(self):
        # ad_101: floor(135/1024.2*160)=21 -> 21*(9.20-0.55)-135 = 46.65
        plan = _plan(SCORED["case_59"])
        self.assertEqual(_alloc_set(plan["allocations_json"]), {("ad_101", "scope_340", 135)})
        proj = {m["ad_variant_id"]: m["projection"] for m in plan["decision_metrics_json"] if "projection" in m}
        self.assertEqual(proj["ad_101"]["value"], 46.65)

    def test_case_63_uncapped_scope_block(self):
        plan = _plan(SCORED["case_63"])
        self.assertEqual(_alloc_set(plan["allocations_json"]), {("ad_28", "scope_345", 131)})

    def test_case_148_zero_ad_limit_is_hard_stop(self):
        plan = _plan(SCORED["case_148"])
        self.assertEqual(_alloc_set(plan["allocations_json"]), {("ad_47", "scope_722", 60)})
        self.assertEqual(plan["unallocated_budget_usd"], 60)


class TestInvariants(unittest.TestCase):
    def test_scored_plans_respect_budget_caps_and_eligibility(self):
        ds = load_dataset()
        for cid, req in SCORED.items():
            plan = _plan(req)
            budget = float(req["budget_usd"])
            total = sum(a["allocation_usd"] for a in plan["allocations_json"])
            self.assertLessEqual(total, budget + 1e-9, cid)
            self.assertAlmostEqual(total + float(plan["unallocated_budget_usd"]), budget, places=2, msg=cid)
            rt = Retrieval(req, ds)
            per_scope = Counter()
            for a in plan["allocations_json"]:
                scope = ds.scopes[a["scope"]["scope_id"]]
                self.assertEqual(scope["case_id"], cid)
                self.assertEqual(scope["eligible"], 1, cid)
                self.assertEqual(ds.ads[a["ad_variant_id"]]["ad_source"], "campaign", cid)
                lim = rt.get_ad_limits(scope["scope_id"]).get(a["ad_variant_id"])
                if lim and lim["in_force"]:
                    self.assertLessEqual(a["allocation_usd"], lim["in_force"]["max_spend_usd"] + 1e-9, cid)
                per_scope[scope["scope_id"]] += a["allocation_usd"]
            for sid, spent in per_scope.items():
                cap = ds.scopes[sid]["max_spend_usd"]
                if cap is not None:
                    self.assertLessEqual(spent, cap + 1e-9, cid)


if __name__ == "__main__":
    unittest.main()
