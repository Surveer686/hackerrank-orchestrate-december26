"""Per-request planning pipeline.

retrieval (tools) -> question rules -> metrics -> allocation -> plan + trace.
Comparisons (Phase 4) and model-written creative advice and rationale (Phase 5) come later.
"""
from __future__ import annotations

import json

from . import config
from .allocate import allocate, parse_question_rules, value_map
from .compare import analyze_tests, propose_test, public_comparison
from .writer import merge, needs_writer, write_case
from .metrics import compute_metrics, public
from .tools import retrieve_case


def plan_case(request: dict, write_trace: bool = True) -> dict:
    evidence = retrieve_case(request)
    rules = parse_question_rules(request)
    values = value_map(evidence, rules)
    metrics = compute_metrics(evidence, value_per_outcome=values)
    result = allocate(evidence, metrics, rules)
    analyzed = analyze_tests(evidence, value_per_outcome=values)
    proposal = propose_test(evidence, result, metrics, analyzed)
    comparisons = analyzed + ([proposal] if proposal else [])

    metric_rows = []
    for m in metrics:
        row = public(m)
        if m.get("_projection"):
            row["projection"] = {k: v for k, v in m["_projection"].items() if k != "limit_id"}
        metric_rows.append(row)

    plan = {
        "case_id": request["case_id"],
        "allocations_json": result["allocations"],
        "unallocated_budget_usd": result["unallocated_budget_usd"],
        "decision_metrics_json": metric_rows,
        "creative_recommendations_json": [],
        "comparisons_json": [public_comparison(c) for c in comparisons],
        "evidence_refs_json": _evidence_refs(request, evidence, metrics, result, analyzed),
        "rationale": _rationale(request, result, analyzed, proposal),
    }
    written, writer_notes = None, []
    if needs_writer(request, proposal, analyzed):
        try:
            written = write_case(evidence, rules, metrics, result, analyzed, proposal)
        except Exception as e:  # one case's model failure must not stop the run
            writer_notes.append(f"writer error: {type(e).__name__}: {e}")
        writer_notes += merge(plan, written, evidence, analyzed, proposal, plan["rationale"])

    if write_trace:
        _write_trace(request, evidence, rules, metrics, result, comparisons,
                     {"used": written is not None, "notes": writer_notes,
                      "output": {k: v for k, v in (written or {}).items() if not k.startswith("_")}})
    return plan


def _evidence_refs(request, evidence, metrics, result, analyzed=()) -> list[dict]:
    refs = [{"source_id": request["case_id"],
             "detail": f"Request: ${request['budget_usd']} budget, objective {request['objective']}, "
                       f"{request['secondary_metric']} {request['secondary_operator']} {request['secondary_limit_pct']}%."}]
    seen = {request["case_id"]}

    def add(sid, detail):
        if sid and sid not in seen:
            seen.add(sid)
            refs.append({"source_id": sid, "detail": detail})

    if evidence.get("brief"):
        add(evidence["brief"]["campaign_id"], "Campaign brief: goal, qualifying outcome and budget.")
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    for a in result["allocations"]:
        s = scopes[a["scope"]["scope_id"]]
        cap = f"a ${s['max_spend_usd']:g} cap" if s["max_spend_usd"] is not None else "no scope cap"
        add(s["scope_id"], f"Eligible scope {s.get('region') or s['country']} with {cap}.")
    for m in metrics:
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        for rid in m["_outcome_reports"]:
            add(rid, f"{ad} in {sid}: {m['qualifying_outcomes']} qualifying outcomes on ${m['spend_usd']} spend."
                if m["qualifying_outcomes"] is not None else f"{ad} in {sid}: qualifying outcome count not settled.")
        for rid in m["_secondary_reports"]:
            add(rid, f"{ad} in {sid}: {request['secondary_metric']} {m['secondary']['value']}% "
                     f"({m['secondary']['status']}).")
    for d in result["decisions"]:
        if d.get("limit_id"):
            add(d["limit_id"], f"Ad limit in force for {d['ad_variant_id']} in {d['scope_id']}.")
    for c in analyzed:
        add(c["comparison_id"], f"Completed comparison of {' vs '.join(c['arms'])}: {', '.join(c['varied'])[:160]}.")
        for a in c["_arm_metrics"]:
            for did in a["deliveries"]:
                add(did, f"{c['comparison_id']} {a['arm_id']} delivery ({a['ad_variant_id']}).")
            for rid in a["metrics"]["_outcome_reports"] + a["metrics"]["_secondary_reports"]:
                add(rid, f"{c['comparison_id']} {a['arm_id']} result used in the finding.")
    return refs


def _rationale(request, result, analyzed=(), proposal=None) -> str:
    funded = [d for d in result["decisions"] if d["funded"]]
    budget = float(request["budget_usd"] or 0)
    parts = []
    if funded:
        parts.append("Funded " + "; ".join(f"{d['ad_variant_id']} in {d['scope_id']} ${d['funded']:g}" for d in funded)
                     + f", ranked by {request['objective']} among placements that meet the "
                       f"{request['secondary_operator']} {request['secondary_limit_pct']}% {request['secondary_metric']} limit.")
    else:
        parts.append("No placement has confirmed evidence that meets the objective and secondary limit, so nothing is funded.")
    if result["unallocated_budget_usd"]:
        parts.append(f"${result['unallocated_budget_usd']:g} of ${budget:g} stays unallocated because no further supported placement can absorb it.")
    for c in analyzed:
        parts.append(f"Completed test {c['comparison_id']}: " + c["finding"])
    if proposal:
        cost = ""
        if "estimated_cost_usd" in proposal:
            cost = (f" It costs ${proposal['estimated_cost_usd']:g} against ${proposal['available_for_test_usd']:g} left after the rollout, so it "
                    + ("fits the budget." if proposal["fits_budget"] else f"is ${proposal['shortfall_usd']:g} short."))
        parts.append(f"Proposed test on {proposal['varied'][0]}: {proposal['decision_rule']}{cost}")
    return " ".join(parts)


def _write_trace(request, evidence, rules, metrics, result, comparisons=(), writer=None) -> None:
    config.TRACES_DIR.mkdir(parents=True, exist_ok=True)
    trace = {
        "case_id": request["case_id"],
        "as_of": request["as_of"],
        "tool_calls": evidence["tool_calls"],
        "question_rules": rules,
        "metrics": metrics,
        "allocation_decisions": result["decisions"],
        "comparisons": list(comparisons),
        "writer": writer,
        "allocations": result["allocations"],
        "unallocated_budget_usd": result["unallocated_budget_usd"],
    }
    path = config.TRACES_DIR / f"{request['case_id']}.json"
    path.write_text(json.dumps(trace, ensure_ascii=False, indent=1, default=str), encoding="utf-8", newline="\n")
