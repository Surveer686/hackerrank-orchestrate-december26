"""Writer tests that need no model calls: fallback recommendations and validation of model output.

Run: python -m unittest discover -s code/tests -v
"""
from __future__ import annotations

import csv
import json
import os
import sys
import unittest
from pathlib import Path

os.environ["CAMPAIGN_AGENT_OFFLINE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.allocate import allocate, parse_question_rules, value_map  # noqa: E402
from agent.compare import analyze_tests, propose_test, public_comparison  # noqa: E402
from agent.metrics import compute_metrics  # noqa: E402
from agent.pipeline import plan_case  # noqa: E402
from agent.tools import retrieve_case  # noqa: E402
from agent.writer import merge, numbers_supported  # noqa: E402


def _read(path: Path) -> dict[str, dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


SAMPLES = _read(config.SAMPLE_REQUESTS_CSV)


def _setup(cid):
    req = SAMPLES[cid]
    ev = retrieve_case(req)
    rules = parse_question_rules(req)
    values = value_map(ev, rules)
    metrics = compute_metrics(ev, value_per_outcome=values)
    result = allocate(ev, metrics, rules)
    analyzed = analyze_tests(ev, values)
    proposal = propose_test(ev, result, metrics, analyzed)
    plan = {"creative_recommendations_json": [], "evidence_refs_json": [],
            "comparisons_json": [public_comparison(c) for c in analyzed + ([proposal] if proposal else [])],
            "rationale": "deterministic"}
    return ev, analyzed, proposal, plan


class TestFallback(unittest.TestCase):
    def test_case_01_picks_sample_segment(self):
        rec = plan_case(SAMPLES["case_01"], write_trace=False)["creative_recommendations_json"][0]
        self.assertEqual((rec["ad_variant_id"], rec["reference"], rec["source_id"]),
                         ("ad_13", "00:03–00:04", "video-segment_02"))

    def test_case_34_picks_sample_segment(self):
        rec = plan_case(SAMPLES["case_34"], write_trace=False)["creative_recommendations_json"][0]
        self.assertEqual((rec["reference"], rec["source_id"]), ("00:04–00:07.8", "video-segment_473"))
        self.assertIn("29 CTA clicks from 549", rec["reason"])


class TestTimestamps(unittest.TestCase):
    def test_seconds_written_as_minutes_are_fixed(self):
        from agent.creative import fix_timestamps
        self.assertEqual(fix_timestamps("06:00 to 11:02", 11.97), ("00:06 to 00:11", True))
        self.assertEqual(fix_timestamps("00:04–00:07.8", 10.0), ("00:04–00:07.8", True))
        self.assertFalse(fix_timestamps("00:45", 11.97)[1])

    def test_rec_with_impossible_time_loses_reference(self):
        from agent.writer import check_rec_timestamps
        rec = {"ad_variant_id": "ad_139", "reference": "00:45–00:50",
               "proposed_change": "Move the scene from 00:45 to 00:50 to the start.", "reason": "r"}
        notes = check_rec_timestamps(rec)
        self.assertIsNone(rec["reference"])
        self.assertNotIn("00:45", rec["proposed_change"])
        self.assertTrue(notes)


class TestValidation(unittest.TestCase):
    def test_numbers_supported(self):
        facts = json.dumps({"cost": 4.77, "limit": 10, "budget": 180})
        self.assertTrue(numbers_supported("Costs $4.77 and stays under 10%.", facts)[0])
        ok, missing = numbers_supported("Costs $3.10 per order.", facts)
        self.assertFalse(ok)
        self.assertEqual(missing, ["3.10"])

    def test_merge_drops_unknown_ids_and_bad_rationale(self):
        ev, analyzed, proposal, plan = _setup("case_01")
        written = {
            "creative_recommendations": [
                {"ad_variant_id": "ad_999", "element": "x", "proposed_change": "y", "reference": None,
                 "reason": "z", "source_id": None},
                {"ad_variant_id": "ad_13", "element": "video opening", "proposed_change": "Open on the phone.",
                 "reference": "00:03–00:04", "reason": "r", "source_id": "made-up_1"},
            ],
            "proposal": {"arms": ["A", "B"], "varied": ["opening scene"], "held_fixed": ["copy"],
                         "decision_rule": "Switch if cheaper and uninstalls stay at or below 10%."},
            "comparison_notes": [],
            "rationale": "This saves $12345 per order.",
            "evidence": [{"source_id": "not-a-source", "detail": "x"}],
            "_facts_text": json.dumps({"limit": 10}),
        }
        notes = merge(plan, written, ev, analyzed, proposal, "deterministic")
        recs = plan["creative_recommendations_json"]
        self.assertEqual([r["ad_variant_id"] for r in recs], ["ad_13"])
        self.assertIsNone(recs[0]["source_id"])
        self.assertEqual(plan["rationale"], "deterministic")
        self.assertTrue(any("rejected" in n for n in notes))
        self.assertNotIn("not-a-source", [e["source_id"] for e in plan["evidence_refs_json"]])
        prop = next(c for c in plan["comparisons_json"] if c["status"] == "proposed")
        self.assertEqual(prop["varied"], ["opening scene"])


if __name__ == "__main__":
    unittest.main()
