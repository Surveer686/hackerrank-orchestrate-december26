"""Metric-engine tests on records traced by hand from the samples and scored edge cases.

Run: python -m unittest discover -s code/tests -v
"""
from __future__ import annotations

import os
os.environ["CAMPAIGN_AGENT_OFFLINE"] = "1"  # tests never call the model
import csv
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.metrics import compute_metrics, fundable, meets_limit, project_outcomes  # noqa: E402
from agent.tools import retrieve_case  # noqa: E402


def _requests(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


SAMPLES = _requests(config.SAMPLE_REQUESTS_CSV)
SCORED = _requests(config.REQUESTS_CSV)


def _rows(req: dict, **kw) -> dict:
    return {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in compute_metrics(retrieve_case(req), **kw)}


class TestCostPerOutcome(unittest.TestCase):
    def test_case_02_values_and_limits(self):
        rows = _rows(SAMPLES["case_02"])
        m = rows[("ad_01", "scope_40")]  # 62 / 13; 1 / 14
        self.assertEqual(m["primary"]["value"], 4.77)
        self.assertEqual(m["qualifying_outcomes"], 13)
        self.assertEqual(m["secondary"]["value"], 7.14)
        self.assertIs(m["secondary"]["meets_limit"], True)
        self.assertIs(rows[("ad_02", "scope_54")]["secondary"]["meets_limit"], False)  # 19.23 > 8

    def test_case_02_ineligible_scopes_left_out(self):
        rows = _rows(SAMPLES["case_02"])
        self.assertEqual({k[1] for k in rows}, {"scope_40", "scope_54"})
        with_inel = _rows(SAMPLES["case_02"], include_ineligible=True)
        self.assertIn(("ad_03", "scope_35"), with_inel)
        self.assertFalse(fundable(with_inel[("ad_03", "scope_35")]))

    def test_case_01_pending_secondary(self):
        m = _rows(SAMPLES["case_01"])[("ad_12", "scope_29")]
        self.assertEqual(m["primary"]["value"], 10)
        self.assertEqual(m["secondary"]["status"], "pending")
        self.assertIsNone(m["secondary"]["value"])
        self.assertIsNone(m["secondary"]["meets_limit"])
        self.assertFalse(fundable(m))


class TestOtherObjectives(unittest.TestCase):
    def test_case_12_net_value(self):
        m = _rows(SAMPLES["case_12"])[("ad_51", "scope_46")]  # 19 * 26 - 58
        self.assertEqual(m["primary"]["value"], 436)
        self.assertEqual(m["primary"]["unit"], "USD")

    def test_net_value_per_ad_override_and_incentive(self):
        m = _rows(SAMPLES["case_12"], value_per_outcome={"ad_51": 30.0}, incentive_per_outcome=2.0)
        self.assertEqual(m[("ad_51", "scope_46")]["primary"]["value"], 19 * 28 - 58)
        self.assertEqual(m[("ad_53", "scope_46")]["primary"]["status"], "unavailable")  # no value for ad_53

    def test_case_03_max_confirmed_outcomes(self):
        m = _rows(SAMPLES["case_03"])[("ad_08", "scope_76")]
        self.assertEqual(m["primary"]["value"], 19)
        self.assertEqual(m["primary"]["unit"], "count")


class TestScoredEdgeCases(unittest.TestCase):
    def test_case_164_dashboard_export_not_qualifying(self):
        # Signed reconciliation (23) beats the newer operational dashboard export (27).
        m = _rows(SCORED["case_164"])[("ad_01", "scope_400")]
        self.assertEqual(m["qualifying_outcomes"], 23)
        self.assertEqual(m["_outcome_reports"], ["outcome-report_1879"])

    def test_case_55_zero_outcomes_unavailable(self):
        m = _rows(SCORED["case_55"])[("ad_46", "scope_338")]
        self.assertEqual(m["qualifying_outcomes"], 0)
        self.assertEqual(m["primary"]["status"], "unavailable")
        self.assertIsNone(m["primary"]["value"])

    def test_case_58_pooled_deliveries_pending(self):
        m = _rows(SCORED["case_58"])[("ad_184", "scope_241")]
        self.assertEqual(m["_deliveries"], ["delivery_698", "delivery_699"])
        self.assertEqual(m["primary"]["status"], "pending")
        self.assertIsNone(m["qualifying_outcomes"])

    def test_case_107_pooled_deliveries_confirmed(self):
        m = _rows(SCORED["case_107"])[("ad_156", "scope_160")]
        self.assertEqual(m["spend_usd"], 582.48)            # 349.44 + 233.04
        self.assertEqual(m["qualifying_outcomes"], 168)     # 40 + 128
        self.assertEqual(m["primary"]["value"], 3.47)
        self.assertEqual(m["secondary"]["value"], 8.55)     # 80 / 936


class TestHelpers(unittest.TestCase):
    def test_meets_limit_operators(self):
        self.assertTrue(meets_limit(10, "<=", 10))
        self.assertFalse(meets_limit(10.01, "<=", 10))
        self.assertTrue(meets_limit(50, ">=", 40))
        self.assertIsNone(meets_limit(None, "<=", 10))

    def test_project_outcomes_rounds_down(self):
        self.assertEqual(project_outcomes(500, 1453.08, 108), 37)  # 37.16 -> 37
        self.assertIsNone(project_outcomes(500, 0, 10))


class TestAllRequests(unittest.TestCase):
    def test_every_request_computes(self):
        for req in list(SCORED.values()) + list(SAMPLES.values()):
            for m in compute_metrics(retrieve_case(req)):
                if m["primary"]["status"] == "confirmed":
                    self.assertIsNotNone(m["primary"]["value"], req["case_id"])
                if m["secondary"]["status"] == "confirmed":
                    self.assertIsNotNone(m["secondary"]["meets_limit"], req["case_id"])


if __name__ == "__main__":
    unittest.main()
