"""Retrieval and cutoff tests on records traced by hand from the worked samples.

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
from agent.data import load_dataset  # noqa: E402
from agent.tools import CONFIRMED, PENDING, Retrieval, retrieve_case  # noqa: E402


def _requests(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


SAMPLES = _requests(config.SAMPLE_REQUESTS_CSV)
SCORED = _requests(config.REQUESTS_CSV)


class TestBriefs(unittest.TestCase):
    def test_all_briefs_parse(self):
        ds = load_dataset()
        self.assertEqual(len(ds.briefs), 30)
        target = ds.briefs["campaign_02"]
        self.assertEqual(target["total_budget_usd"], 650.0)
        self.assertEqual(target["testing_allowance_usd"], 320.0)
        self.assertIn("featured SKU", target["qualifying_outcome"])


class TestCase01Starbucks(unittest.TestCase):
    """Boston comparison settled; Seattle text uninstalls pending at the cutoff."""

    def setUp(self):
        self.ev = retrieve_case(SAMPLES["case_01"])

    def test_scopes_and_deliveries(self):
        self.assertEqual({s["scope_id"] for s in self.ev["scopes"]}, {"scope_29", "scope_110"})
        self.assertEqual([d["delivery_id"] for d in self.ev["deliveries"]],
                         ["delivery_01", "delivery_02", "delivery_03", "delivery_04"])

    def test_outcome_snapshot(self):
        o = self.ev["per_delivery"]["delivery_01"]["outcomes"]["first_fulfilled_attributed_app_order"]
        self.assertEqual(o["status"], CONFIRMED)
        self.assertEqual(o["row"]["count"], 12)
        self.assertEqual(o["report_id"], "outcome-report_02")

    def test_pending_secondary_ignores_post_cutoff_report(self):
        s = self.ev["per_delivery"]["delivery_04"]["secondary"]
        self.assertEqual(s["status"], PENDING)
        self.assertEqual(s["report_id"], "secondary-report_04")
        self.assertEqual(s["settles_on"], "2026-06-08")
        self.assertEqual(s["after_cutoff"], ["secondary-report_05"])

    def test_confirmed_secondary(self):
        s = self.ev["per_delivery"]["delivery_01"]["secondary"]
        self.assertEqual(s["status"], CONFIRMED)
        self.assertEqual((s["row"]["numerator"], s["row"]["denominator"]), (3, 25))

    def test_ad_limit(self):
        lim = self.ev["limits"]["scope_110"]["ad_12"]["in_force"]
        self.assertEqual(lim["limit_id"], "ad-limit_01")
        self.assertEqual(lim["max_spend_usd"], 55.0)

    def test_ab_test_visible(self):
        tests = {t["comparison_id"]: t for t in self.ev["ab_tests"]}
        self.assertTrue(tests["ab-test_01"]["visible"])
        self.assertEqual(sorted(tests["ab-test_01"]["arms"]), ["arm_01", "arm_02"])

    def test_tool_calls_logged(self):
        tools = {c["tool"] for c in self.ev["tool_calls"]}
        self.assertTrue({"get_brief", "get_scopes", "get_outcomes", "get_secondary", "get_ad_limits"} <= tools)


class TestCase02Ikea(unittest.TestCase):
    def test_ineligible_scope_present_but_flagged(self):
        ev = retrieve_case(SAMPLES["case_02"])
        flags = {s["scope_id"]: s["eligible"] for s in ev["scopes"]}
        self.assertEqual(flags["scope_35"], 0)
        self.assertEqual(flags["scope_40"], 1)
        s = ev["per_delivery"]["delivery_17"]["secondary"]
        self.assertEqual(s["status"], PENDING)


class TestLimitResolution(unittest.TestCase):
    def test_latest_effective_limit_wins_and_future_window_ignored(self):
        # case_100: provisional $75 (Apr 28) -> signed $95 (May 4) -> next window $160 (effective May 10)
        rt = Retrieval(SCORED["case_100"])
        limits = rt.get_ad_limits(_scope_of("ad-limit_493"))
        entry = next(v for v in limits.values() if v["in_force"] and v["in_force"]["limit_id"] == "ad-limit_494")
        self.assertEqual(entry["in_force"]["max_spend_usd"], 95.0)
        self.assertEqual(entry["superseded"], ["ad-limit_493"])
        self.assertEqual([r["limit_id"] for r in entry["future"]], ["ad-limit_496"])

    def test_zero_limit_is_in_force(self):
        rt = Retrieval(SAMPLES["case_17"])
        lim = rt.get_ad_limits("scope_114")["ad_71"]["in_force"]
        self.assertEqual(lim["max_spend_usd"], 0.0)


def _scope_of(limit_id: str) -> str:
    ds = load_dataset()
    for scope_id, rows in ds.limits_by_scope.items():
        if any(r["limit_id"] == limit_id for r in rows):
            return scope_id
    raise KeyError(limit_id)


class TestAllRequestsRetrieve(unittest.TestCase):
    def test_every_request_has_brief_scopes_and_deliveries(self):
        for cid, req in {**SAMPLES, **SCORED}.items():
            ev = retrieve_case(req)
            self.assertIsNotNone(ev["brief"], cid)
            self.assertTrue(ev["scopes"], cid)
            self.assertTrue(ev["deliveries"], cid)


if __name__ == "__main__":
    unittest.main()
