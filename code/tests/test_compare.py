"""Comparison tests: analyzed A/B results, pooling, credit rules and proposed-test feasibility.

Run: python -m unittest discover -s code/tests -v
"""
from __future__ import annotations

import os
os.environ["CAMPAIGN_AGENT_OFFLINE"] = "1"  # tests never call the model
import csv
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.compare import test_prices, wants_proposal  # noqa: E402
from agent.pipeline import plan_case  # noqa: E402


def _read(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


SAMPLES = _read(config.SAMPLE_REQUESTS_CSV)
EXPECTED = _read(config.SAMPLE_OUTPUT_CSV)
SCORED = _read(config.REQUESTS_CSV)


def _cmps(req) -> list[dict]:
    return plan_case(req, write_trace=False)["comparisons_json"]


def _sig(cmps) -> tuple:
    return (sorted(c.get("comparison_id") or "" for c in cmps if c["status"] == "analyzed"),
            sum(c["status"] == "proposed" for c in cmps))


class TestSamples(unittest.TestCase):
    def test_comparison_signature_matches_every_sample(self):
        for cid, req in SAMPLES.items():
            with self.subTest(case=cid):
                self.assertEqual(_sig(_cmps(req)), _sig(json.loads(EXPECTED[cid]["comparisons_json"])))

    def test_case_01_arm_results(self):
        c = next(x for x in _cmps(SAMPLES["case_01"]) if x["status"] == "analyzed")
        self.assertEqual(c["comparison_id"], "ab-test_01")
        self.assertEqual(c["arms"], ["arm_01", "arm_02"])
        arms = {a["arm_id"]: a for a in c["arm_results"]}
        self.assertEqual(arms["arm_01"]["primary"]["value"], 6)
        self.assertIs(arms["arm_01"]["secondary"]["meets_limit"], False)   # 12% > 10%
        self.assertEqual(arms["arm_02"]["primary"]["value"], 9)
        self.assertIs(arms["arm_02"]["secondary"]["meets_limit"], True)    # 4%
        self.assertEqual(c["varied"], ["The attachment changed from video to text only"])
        self.assertIn("spend", " ".join(c["held_fixed"]))

    def test_case_32_two_changes_not_credited(self):
        c = next(x for x in _cmps(SAMPLES["case_32"]) if x["status"] == "analyzed")
        self.assertEqual(c["varied"], ["cup composition", "featured flavor"])
        self.assertIn("full ads", c["finding"])

    def test_case_637_feasibility_shortfall(self):
        p = next(x for x in _cmps(SAMPLES["case_637"]) if x["status"] == "proposed")
        self.assertEqual(p["estimated_cost_usd"], 50)
        self.assertEqual(p["available_for_test_usd"], 30)
        self.assertIs(p["fits_budget"], False)
        self.assertEqual(p["shortfall_usd"], 20)
        self.assertEqual(p["affordable_per_arm_usd"], 15)

    def test_case_636_feasibility_fits(self):
        p = next(x for x in _cmps(SAMPLES["case_636"]) if x["status"] == "proposed")
        self.assertEqual((p["estimated_cost_usd"], p["available_for_test_usd"], p["fits_budget"]), (50, 60, True))


class TestScored(unittest.TestCase):
    def test_setup_fee_added(self):
        self.assertEqual(test_prices(SCORED["case_121"]), {"per_arm_usd": 27.0, "fee_usd": 6.0})
        p = next(x for x in _cmps(SCORED["case_121"]) if x["status"] == "proposed")
        self.assertEqual(p["estimated_cost_usd"], 60)

    def test_second_treatment_batch_pooled(self):
        c = next(x for x in _cmps(SCORED["case_107"]) if x["status"] == "analyzed")
        arm = next(a for a in c["arm_results"] if a["arm_id"] == "arm_02")
        self.assertEqual(arm["deliveries"], ["delivery_574", "delivery_575"])
        self.assertEqual(arm["qualifying_outcomes"], 168)

    def test_refill_delivery_not_pooled(self):
        c = next(x for x in _cmps(SCORED["case_596"]) if x["status"] == "analyzed")
        arm = next(a for a in c["arm_results"] if a["arm_id"] == "arm_02")
        self.assertEqual(len(arm["deliveries"]), 1)
        self.assertIn("refill", c["finding"])

    def test_cta_change_means_whole_ad(self):
        hits = 0
        for req in SCORED.values():
            for c in _cmps(req):
                if c["status"] == "analyzed" and any("CTA changed" in v for v in c["varied"]):
                    hits += 1
                    self.assertGreater(len(c["varied"]), 1)
                    self.assertIn("full ads", c["finding"])
        self.assertGreater(hits, 0)

    def test_proposal_trigger(self):
        self.assertTrue(wants_proposal(SCORED["case_91"]))
        self.assertFalse(wants_proposal(SCORED["case_38"]))


if __name__ == "__main__":
    unittest.main()
