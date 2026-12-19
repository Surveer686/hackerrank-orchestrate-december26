"""Evaluator: review every plan from evidence retrieval to the final decision.

Usage (from the repository root):
    python code/evaluation/main.py                 # scored run: output.csv -> code/evaluation/evaluation.md
    python code/evaluation/main.py --set sample    # sample run, also scored against the worked sample plans

The evaluator reads the raw dataset tables itself and recomputes what it checks; it does not reuse the
agent's metric, allocation or comparison code. For each case it checks:

Evidence   E1 every cited source ID exists
           E2 nothing cited was reported (or delivered) after the as_of cutoff
           E3 the client brief and each funded scope are cited, and the brief was retrieved
           E4 each funded placement cites its qualifying outcome and secondary reports
Reasoning  R1 funded placements' spend, outcomes, primary metric and secondary rate match an independent
              recomputation from records visible at the cutoff
           R2 completed comparisons exist, were reported by the cutoff, and list the recorded arms
           R3 proposed tests: cost fields add up and fits_budget matches the money left
           R4 creative recommendations name client ads, cite real sources, and use times inside the video
           R5 every number in the rationale appears in the case's records or trace
Decision   D1 allocations plus unallocated equal the budget
           D2 funded ads are the client's own and funded scopes are eligible for this case
           D3 spend stays within scope caps and in-force ad limits
           D4 every funded placement meets the secondary limit on confirmed evidence
           D5 money left unallocated is explained (no fundable placement left with room)

Verdict: FAIL if any check fails; PASS WITH NOTES if only advisory checks (E4, R5, D5) raise notes; else PASS.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import operator
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))

from agent import config  # noqa: E402
from agent.creative import fix_timestamps, video_duration_s  # noqa: E402
from agent.data import load_dataset  # noqa: E402  (raw tables only)

OPS = {"<=": operator.le, "<": operator.lt, ">=": operator.ge, ">": operator.gt}
NON_QUALIFYING = re.compile(r"\b(operational|dashboard|provisional)\b", re.I)
NUM = re.compile(r"(?<![\w.])\$?(\d+(?:,\d{3})*(?:\.\d+)?)%?")
ADVISORY = {"E4", "R5", "D5"}


# ------------------------------------------------------------------ independent recomputation
def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def visible_outcome(ds, delivery_id, event, as_of):
    """Latest qualifying outcome snapshot for a delivery at the cutoff: (count|None, report_id|None)."""
    rows = [r for r in ds.outcomes_by_delivery.get(delivery_id, [])
            if r["event"] == event and r["reported_on"] <= as_of
            and not NON_QUALIFYING.search(r.get("measurement_definition") or "")]
    if not rows:
        return None, None
    r = max(rows, key=lambda r: (r["reported_on"], r["report_id"]))
    return r["count"], r["report_id"]


def visible_secondary(ds, delivery_id, metric, as_of):
    rows = [r for r in ds.secondary_by_delivery.get(delivery_id, [])
            if r["metric"] == metric and r["reported_on"] <= as_of]
    if not rows:
        return None
    return max(rows, key=lambda r: (r["reported_on"], r["report_id"]))


def recompute(ds, req, ad_id, scope_id):
    as_of = req["as_of"]
    dels = [d for d in ds.deliveries_by_scope.get(scope_id, [])
            if d["ad_id"] == ad_id and d["delivery_date"] <= as_of]
    spend = round(sum(d["spend_usd"] or 0 for d in dels), 2)
    outcomes, pending, out_ids, sec_ids = 0, False, [], []
    num = den = 0
    sec_missing = False
    for d in dels:
        c, rid = visible_outcome(ds, d["delivery_id"], req["success_event"], as_of)
        if rid:
            out_ids.append(rid)
        if c is None:
            pending = True
        else:
            outcomes += c
        s = visible_secondary(ds, d["delivery_id"], req["secondary_metric"], as_of)
        if s is None or s["numerator"] is None or s["denominator"] in (None, 0):
            sec_missing = True
            if s:
                sec_ids.append(s["report_id"])
        else:
            num += s["numerator"]
            den += s["denominator"]
            sec_ids.append(s["report_id"])
    rate = round(num / den * 100, 2) if den and not sec_missing else None
    limit = _num(req["secondary_limit_pct"])
    op = OPS.get(req["secondary_operator"])
    meets = bool(op(rate, limit)) if rate is not None and op and limit is not None else None
    cpo = round(spend / outcomes, 2) if outcomes and not pending else None
    return {"deliveries": [d["delivery_id"] for d in dels], "spend": spend, "outcomes": outcomes,
            "pending": pending, "cost_per_outcome": cpo, "rate": rate, "meets": meets,
            "outcome_ids": out_ids, "secondary_ids": sec_ids}


def in_force_limit(ds, scope_id, ad_id, as_of):
    rows = [r for r in ds.limits_by_scope.get(scope_id, [])
            if r["ad_id"] == ad_id and (r["effective_on"] or "") <= as_of and r["reported_on"] <= as_of]
    return max(rows, key=lambda r: (r["effective_on"], r["reported_on"])) if rows else None


def reported_on(ds, sid):
    """Date a cited record became visible (None for static records such as ads, briefs, scopes)."""
    if sid in ds.deliveries:
        return ds.deliveries[sid]["delivery_date"]
    return _REPORT_DATES.get(sid)


_REPORT_DATES: dict[str, str] = {}


def _index_dates(ds):
    for group in (ds.outcomes_by_delivery, ds.secondary_by_delivery):
        for rows in group.values():
            for r in rows:
                _REPORT_DATES[r["report_id"]] = r["reported_on"]
    for rows in ds.limits_by_scope.values():
        for r in rows:
            _REPORT_DATES[r["limit_id"]] = max(r["reported_on"], r["effective_on"] or "")
    for cid, rows in ds.ab_by_comparison.items():
        _REPORT_DATES[cid] = max(r["reported_on"] for r in rows)
        for r in rows:
            _REPORT_DATES[r["arm_id"]] = r["reported_on"]
    for rows in ds.segments_by_delivery.values():
        for r in rows:
            if r.get("reported_on"):
                _REPORT_DATES[r["segment_report_id"]] = r["reported_on"]


# ------------------------------------------------------------------ checks
class Case:
    def __init__(self, cid):
        self.cid = cid
        self.results: dict[str, tuple[str, str]] = {}  # check -> (status, detail)
        self.stats: Counter = Counter()

    def ok(self, check, detail=""):
        self.results.setdefault(check, ("pass", detail))

    def fail(self, check, detail):
        prev = self.results.get(check)
        if prev and prev[0] == "fail":
            detail = prev[1] + "; " + detail
        self.results[check] = ("fail", detail)

    def note(self, check, detail):
        prev = self.results.get(check)
        if prev and prev[0] == "fail":
            return
        if prev and prev[0] == "note":
            detail = prev[1] + "; " + detail
        self.results[check] = ("note", detail)

    @property
    def verdict(self):
        st = [(k, s) for k, (s, _) in self.results.items()]
        if any(s == "fail" for _, s in st):
            return "FAIL"
        if any(s == "note" for _, s in st):
            return "PASS WITH NOTES"
        return "PASS"


def _j(cell):
    return json.loads(cell) if cell else []


def evaluate_case(ds, req, row, trace) -> Case:
    c = Case(req["case_id"])
    as_of = req["as_of"]
    budget = float(req["budget_usd"])
    allocs = _j(row["allocations_json"])
    refs = _j(row["evidence_refs_json"])
    comps = _j(row["comparisons_json"])
    recs = _j(row["creative_recommendations_json"])
    cited = [e.get("source_id") for e in refs]
    cited_set = set(cited)
    scopes = {s["scope_id"]: s for s in ds.scopes_by_case.get(req["case_id"], [])}
    client_ads = {a["ad_id"] for a in ds.ads_by_campaign.get(req["campaign_id"], []) if a["ad_source"] == "campaign"}
    funded = [(a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs
              if float(a["allocation_usd"]) > 0]

    # ---------------- Evidence
    unknown = [s for s in cited if s not in ds.source_ids and s != req["case_id"]]
    c.fail("E1", f"unknown source IDs {unknown[:4]}") if unknown else c.ok("E1", f"{len(cited)} citations resolve")

    late = [s for s in cited if (reported_on(ds, s) or "") > as_of]
    c.fail("E2", f"cites records after the {as_of} cutoff: {late[:4]}") if late else c.ok("E2", f"all cited records dated on or before {as_of}")

    missing = []
    if req["campaign_id"] not in cited_set:
        missing.append(f"brief {req['campaign_id']}")
    missing += [f"scope {s}" for _, s, _ in funded if s not in cited_set]
    brief_called = any(t.get("tool") == "get_brief" and t.get("args", {}).get("campaign_id") == req["campaign_id"]
                       for t in (trace or {}).get("tool_calls", []))
    if trace is not None and not brief_called:
        missing.append("get_brief not called for the client campaign")
    c.fail("E3", "; ".join(missing)) if missing else c.ok("E3", "brief retrieved and cited; funded scopes cited")

    # ---------------- Reasoning R1 + Decision D4 (independent recomputation)
    trace_metrics = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in (trace or {}).get("metrics", [])}
    c.stats["citations"] += len(cited)
    c.stats["funded placements recomputed"] += len(funded)
    c.stats["completed comparisons"] += sum(1 for x in comps if x.get("status") == "analyzed")
    c.stats["proposed tests"] += sum(1 for x in comps if x.get("status") == "proposed")
    c.stats["priced proposed tests"] += sum(1 for x in comps if x.get("estimated_cost_usd") is not None)
    c.stats["creative recommendations"] += len(recs)
    c.stats["cases with money unallocated"] += float(row["unallocated_budget_usd"]) > 0.5
    for ad, sc, amt in funded:
        r = recompute(ds, req, ad, sc)
        need = [i for i in r["outcome_ids"] + r["secondary_ids"] if i not in cited_set]
        if need:
            c.note("E4", f"{ad}/{sc} does not cite {need[:3]}")
        else:
            c.ok("E4", "funded placements cite their outcome and secondary reports")
        m = trace_metrics.get((ad, sc))
        if m is None:
            c.fail("R1", f"no metric row for funded {ad}/{sc}")
        else:
            bad = []
            if abs((m.get("spend_usd") or 0) - r["spend"]) > 0.01:
                bad.append(f"spend {m.get('spend_usd')} vs {r['spend']}")
            if not r["pending"] and m.get("qualifying_outcomes") is not None and m["qualifying_outcomes"] != r["outcomes"]:
                bad.append(f"outcomes {m['qualifying_outcomes']} vs {r['outcomes']}")
            p = m.get("primary") or {}
            if p.get("name") == "cost_per_outcome" and r["cost_per_outcome"] is not None and p.get("value") is not None \
                    and abs(p["value"] - r["cost_per_outcome"]) > 0.01:
                bad.append(f"cost per outcome {p['value']} vs {r['cost_per_outcome']}")
            s = m.get("secondary") or {}
            if r["rate"] is not None and s.get("value") is not None and abs(s["value"] - r["rate"]) > 0.01:
                bad.append(f"secondary {s['value']}% vs {r['rate']}%")
            if bad:
                c.fail("R1", f"{ad}/{sc}: " + ", ".join(bad))
            else:
                c.ok("R1", "funded metrics match independent recomputation")
        if r["meets"] is not True:
            why = "pending or missing" if r["meets"] is None else f"{r['rate']}% fails {req['secondary_operator']} {req['secondary_limit_pct']}%"
            c.fail("D4", f"{ad}/{sc} secondary {why}")
        else:
            c.ok("D4", "every funded placement meets the secondary limit on confirmed evidence")
    if not funded:
        c.ok("E4", "nothing funded")
        c.ok("R1", "nothing funded")
        c.ok("D4", "nothing funded")

    # ---------------- R2 completed comparisons
    for comp in comps:
        if comp.get("status") != "analyzed":
            continue
        cid = comp.get("comparison_id")
        rows = ds.ab_by_comparison.get(cid)
        if not rows:
            c.fail("R2", f"{cid} not in ab_tests")
            continue
        if max(r["reported_on"] for r in rows) > as_of:
            c.fail("R2", f"{cid} reported after the cutoff")
        recorded = {r["arm_id"] for r in rows}
        listed = {a.get("arm_id") for a in comp.get("arm_results", []) if isinstance(a, dict)} or set()
        if listed and not listed <= recorded:
            c.fail("R2", f"{cid} lists arms not recorded: {sorted(listed - recorded)}")
        if comp.get("varied") in (None, [], ""):
            c.fail("R2", f"{cid} does not say what varied")
        c.ok("R2", "completed comparisons exist, are visible at the cutoff and name the recorded arms")
    c.ok("R2", "no completed comparison used")

    # ---------------- R3 proposed tests
    for comp in comps:
        if comp.get("status") != "proposed":
            continue
        if len(comp.get("arms") or []) != 2 or not comp.get("decision_rule"):
            c.fail("R3", "proposed test needs two arms and a decision rule")
        est, avail = comp.get("estimated_cost_usd"), comp.get("available_for_test_usd")
        if est is not None and avail is not None:
            if abs(avail - float(row["unallocated_budget_usd"])) > 0.01:
                c.fail("R3", f"available_for_test_usd {avail} differs from unallocated {row['unallocated_budget_usd']}")
            if bool(comp.get("fits_budget")) != (est <= avail + 1e-9):
                c.fail("R3", f"fits_budget={comp.get('fits_budget')} but cost {est} vs available {avail}")
            per, fee = comp.get("per_arm_minimum_usd"), comp.get("setup_fee_usd") or 0
            if per is not None and abs(est - (2 * per + fee)) > 0.01:
                c.fail("R3", f"estimated cost {est} is not 2 x {per} + {fee}")
        elif re.search(r"per arm|minimum|setup fee|afford", req["question"], re.I):
            c.fail("R3", "question prices the test but the proposal has no cost check")
        c.ok("R3", "proposed test has two arms, a decision rule and consistent cost fields")
    c.ok("R3", "no test proposed")

    # ---------------- R4 creative recommendations
    for rec in recs:
        ad = rec.get("ad_variant_id")
        if ad and ad not in client_ads:
            c.fail("R4", f"recommendation for non-client ad {ad}")
        sid = rec.get("source_id")
        if sid and sid not in ds.source_ids:
            c.fail("R4", f"unknown source {sid}")
        if sid and sid.startswith("video-segment") and ad:
            seg_ads = {d["ad_id"] for d in ds.deliveries.values()
                       if any(s["segment_report_id"] == sid for s in ds.segments_by_delivery.get(d["delivery_id"], []))}
            if ad not in seg_ads:
                c.fail("R4", f"{sid} is not a segment of {ad}")
        dur = video_duration_s(ad) if ad else None
        if dur is not None:
            c.stats["video times checked"] += sum(len(re.findall(r"\d{1,2}:\d{2}", rec.get(f) or ""))
                                                  for f in ("reference", "proposed_change"))
            for field in ("reference", "proposed_change"):
                fixed, ok = fix_timestamps(rec.get(field), dur)
                if not ok or fixed != rec.get(field):
                    c.fail("R4", f"{field} time outside the {dur:.1f}s video of {ad}")
        c.ok("R4", f"{len(recs)} creative recommendation(s) checked")
    c.ok("R4", "no creative recommendation")

    # ---------------- R5 rationale numbers
    haystack = json.dumps(trace or {}, default=str) + " " + row["allocations_json"] + " " + row["comparisons_json"] \
        + " " + row["evidence_refs_json"] + " " + json.dumps(req)
    known = {_norm(n) for n in NUM.findall(haystack)} | {_norm(n) for n in re.findall(r"\d+(?:\.\d+)?", haystack)}
    text = re.sub(r"\b\d+[- ](?:day|hour|week|second)s?\b", "", row["rationale"], flags=re.I)
    extra = [n for n in NUM.findall(text) if _norm(n) not in known and _norm(n) not in ("0.00", "1.00", "2.00")]
    c.note("R5", f"numbers not found in the records: {extra[:4]}") if extra else c.ok("R5", "rationale numbers trace to records")

    # ---------------- Decision
    total = round(sum(float(a["allocation_usd"]) for a in allocs), 2)
    unalloc = float(row["unallocated_budget_usd"])
    if abs(total + unalloc - budget) > 0.01 or total > budget + 0.01 or unalloc < -0.01:
        c.fail("D1", f"allocated {total} + unallocated {unalloc} != budget {budget}")
    else:
        c.ok("D1", f"${total:g} allocated + ${unalloc:g} unallocated = ${budget:g}")

    bad = [f"{ad} not a client ad" for ad, _, _ in funded if ad not in client_ads]
    bad += [f"{sc} not eligible for this case" for _, sc, _ in funded if sc not in scopes or not scopes[sc]["eligible"]]
    c.fail("D2", "; ".join(bad)) if bad else c.ok("D2", "funded ads and scopes are eligible")

    per_scope = defaultdict(float)
    for ad, sc, amt in funded:
        per_scope[sc] += amt
        lim = in_force_limit(ds, sc, ad, as_of)
        if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 0.01:
            c.fail("D3", f"{ad}/{sc} ${amt:g} exceeds {lim['limit_id']} ${lim['max_spend_usd']:g}")
    for sc, amt in per_scope.items():
        cap = scopes.get(sc, {}).get("max_spend_usd")
        if cap is not None and amt > cap + 0.01:
            c.fail("D3", f"{sc} ${amt:g} exceeds scope cap ${cap:g}")
    c.ok("D3", "within scope caps and in-force ad limits")

    if unalloc > 0.5:
        block = (trace or {}).get("question_rules", {}).get("block_mode")
        rule = (trace or {}).get("question_rules", {}).get("min_outcomes")
        if not block and not rule:
            spare = []
            for sc, s in scopes.items():
                if not s["eligible"]:
                    continue
                cap = s["max_spend_usd"]
                room_scope = math.inf if cap is None else cap - per_scope.get(sc, 0)
                for ad in client_ads:
                    lim = in_force_limit(ds, sc, ad, as_of)
                    room = room_scope
                    if lim and lim["max_spend_usd"] is not None:
                        room = min(room, lim["max_spend_usd"] - sum(a for x, y, a in funded if x == ad and y == sc))
                    if room < 1:
                        continue
                    r = recompute(ds, req, ad, sc)
                    if r["deliveries"] and r["meets"] and r["outcomes"] > 0 and not r["pending"]:
                        spare.append(f"{ad}/{sc}")
            if spare:
                c.note("D5", f"${unalloc:g} unallocated while {spare[:3]} look fundable with room")
            else:
                c.ok("D5", f"${unalloc:g} unallocated: no fundable placement with room")
        else:
            c.ok("D5", f"${unalloc:g} unallocated under the request's block/minimum-outcome rule")
    else:
        c.ok("D5", "budget fully used")
    return c


def _norm(n):
    try:
        return f"{float(n.replace(',', '')):.2f}"
    except ValueError:
        return n


# ------------------------------------------------------------------ sample agreement
def sample_agreement(out_rows, expected_path):
    exp = {r["case_id"]: r for r in csv.DictReader(open(expected_path, encoding="utf-8"))}
    agree = {}
    for cid, row in out_rows.items():
        e = exp.get(cid)
        if not e:
            continue
        key = lambda cell: sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2))
                                  for a in _j(cell))
        agree[cid] = key(row["allocations_json"]) == key(e["allocations_json"]) and \
            abs(float(row["unallocated_budget_usd"]) - float(e["unallocated_budget_usd"])) < 0.01
    return agree


# ------------------------------------------------------------------ report
CHECK_NAMES = {
    "E1": "citations exist", "E2": "cutoff respected", "E3": "brief and scopes", "E4": "reports cited",
    "R1": "metrics recomputed", "R2": "completed tests", "R3": "proposed test", "R4": "creative claims",
    "R5": "rationale numbers", "D1": "budget adds up", "D2": "eligibility", "D3": "caps and limits",
    "D4": "secondary limit", "D5": "unallocated explained",
}
ORDER = list(CHECK_NAMES)


def reason(case: Case) -> str:
    fails = [f"{k} {d}" for k, (s, d) in case.results.items() if s == "fail"]
    notes = [f"{k} {d}" for k, (s, d) in case.results.items() if s == "note"]
    if fails:
        return "; ".join(fails)
    if notes:
        return "Within limits; " + "; ".join(notes)
    d1 = case.results.get("D1", ("", ""))[1]
    return f"Evidence at the cutoff, recomputed metrics and limits all check out ({d1})."


def steps(case: Case) -> str:
    marks = {"pass": "✓", "note": "!", "fail": "✗"}
    return " ".join(f"{k}{marks[case.results[k][0]]}" for k in ORDER if k in case.results)


def write_report(path, cases, set_name, out_path, agree=None):
    counts = Counter(c.verdict for c in cases)
    check_counts = {k: Counter(c.results[k][0] for c in cases if k in c.results) for k in ORDER}
    lines = [
        "# Evaluation report",
        "",
        f"Generated by `python code/evaluation/main.py{' --set sample' if set_name == 'sample' else ''}` "
        f"on `{out_path.name}` ({len(cases)} cases).",
        "",
        "The evaluator re-reads the raw dataset and recomputes what it checks, independently of the agent's code. "
        "Each case is reviewed from evidence retrieval to the final decision:",
        "",
        "| Step | Check | What is verified |",
        "| --- | --- | --- |",
        "| Evidence | E1 | Every cited source ID exists in the dataset |",
        "| Evidence | E2 | No cited record was reported or delivered after `as_of` |",
        "| Evidence | E3 | The client brief was retrieved and cited; every funded scope is cited |",
        "| Evidence | E4 | Each funded placement cites its visible outcome and secondary reports (advisory) |",
        "| Reasoning | R1 | Funded spend, outcomes, primary metric and secondary rate match an independent recomputation (latest qualifying snapshot per delivery at the cutoff; operational/dashboard/provisional counts excluded) |",
        "| Reasoning | R2 | Completed comparisons exist, were reported by the cutoff, name recorded arms and what varied |",
        "| Reasoning | R3 | Proposed tests have two arms and a decision rule; cost = 2 × per-arm + fee; `fits_budget` matches the money left; priced questions get a cost check |",
        "| Reasoning | R4 | Creative recommendations target client ads, cite real sources (segments of that ad), and use times inside the video |",
        "| Reasoning | R5 | Every number in the rationale appears in the case's records or trace (advisory) |",
        "| Decision | D1 | Allocations + unallocated = budget, nothing negative |",
        "| Decision | D2 | Funded ads are the client's; funded scopes are eligible for this case |",
        "| Decision | D3 | Spend within scope caps and in-force ad limits at the cutoff |",
        "| Decision | D4 | Every funded placement meets the secondary limit on confirmed evidence |",
        "| Decision | D5 | Unallocated money is explained: no fundable placement with room left, or a block/minimum rule applies (advisory) |",
        "",
        "Verdicts: **FAIL** if any check fails; **PASS WITH NOTES** if only advisory checks (E4, R5, D5) raise a note; "
        "otherwise **PASS**. In the steps column ✓ = pass, ! = note, ✗ = fail.",
        "",
        "## Summary",
        "",
        "| Verdict | Cases |",
        "| --- | --- |",
    ]
    for v in ("PASS", "PASS WITH NOTES", "FAIL"):
        lines.append(f"| {v} | {counts.get(v, 0)} |")
    lines += ["", "| Check | Pass | Note | Fail |", "| --- | --- | --- | --- |"]
    for k in ORDER:
        cc = check_counts[k]
        lines.append(f"| {k} {CHECK_NAMES[k]} | {cc.get('pass', 0)} | {cc.get('note', 0)} | {cc.get('fail', 0)} |")
    total_stats = sum((c.stats for c in cases), Counter())
    lines += ["", "What the checks covered:", "", "| Item | Count |", "| --- | --- |"]
    lines += [f"| {k} | {v} |" for k, v in total_stats.items()]
    if agree is not None:
        n = sum(agree.values())
        lines += ["", f"Sample calibration: allocations and unallocated amount match the worked sample plans in "
                      f"{n}/{len(agree)} cases."]
    lines += ["", "## Verdicts", "", "| case_id | Verdict | Reason | Steps |", "| --- | --- | --- | --- |"]
    for c in cases:
        r = reason(c).replace("|", "/").replace("\n", " ")
        lines.append(f"| {c.cid} | {c.verdict} | {r} | {steps(c)} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=["scored", "sample"], default="scored")
    ap.add_argument("--output", type=Path)
    ap.add_argument("--report", type=Path)
    args = ap.parse_args(argv)
    if args.set == "sample":
        req_path, out_path = config.SAMPLE_REQUESTS_CSV, args.output or config.RUNS_DIR / "sample_output.csv"
        report = args.report or config.RUNS_DIR / "sample_evaluation.md"
    else:
        req_path, out_path = config.REQUESTS_CSV, args.output or config.OUTPUT_CSV
        report = args.report or Path(__file__).resolve().parent / "evaluation.md"

    ds = load_dataset()
    _index_dates(ds)
    reqs = list(csv.DictReader(open(req_path, encoding="utf-8")))
    rows = {r["case_id"]: r for r in csv.DictReader(open(out_path, encoding="utf-8"))}
    cases = []
    for req in reqs:
        row = rows.get(req["case_id"])
        if row is None:
            c = Case(req["case_id"])
            c.fail("D1", "no allocation record in the output")
            cases.append(c)
            continue
        tp = config.TRACES_DIR / f"{req['case_id']}.json"
        trace = json.loads(tp.read_text(encoding="utf-8")) if tp.exists() else None
        cases.append(evaluate_case(ds, req, row, trace))
    agree = sample_agreement(rows, config.DATASET_DIR / "sample_output.csv") if args.set == "sample" else None
    counts = write_report(report, cases, args.set, out_path, agree)
    print(f"{len(cases)} cases -> {report}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    if agree is not None:
        print(f"sample allocation agreement {sum(agree.values())}/{len(agree)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
