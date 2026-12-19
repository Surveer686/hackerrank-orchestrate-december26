"""Creative and test writing: one structured Claude call per case that needs creative judgement.

The call receives only computed facts (allocations, metrics, A/B arm results, the proposed-test
skeleton with its cost check, segment engagement, ad copy and creative descriptions) and returns:
creative recommendations, a sharper proposed test, what changed in "presentation" A/B tests, a
rationale, and extra citations. Code then validates everything:
- allocations, amounts, metric values and feasibility numbers are never taken from the model;
- ad IDs and source IDs must exist (unknown ones are dropped);
- a rationale containing a number that is not in the facts is rejected in favour of the
  deterministic one.
Without model access, `fallback_recommendations` gives a deterministic recommendation from the
segment metrics and ad copy.
"""
from __future__ import annotations

import json
import re

from . import llm
from .creative import _TS_PHRASE, describe_media, fix_timestamps, segment_highlights, video_duration_s
from .data import load_dataset
from .metrics import pool_metrics

_CREATIVE_Q = re.compile(r"creative|image|video|timestamp|copy|headline|opening|caption|still|CTA|brief|"
                         r"peer|benchmark|competitor|scene|frame|photo|render|language|sentence|message", re.I)

SYSTEM = """You are the creative strategist on a paid-media team. The planning code has already decided \
today's budget split from settled evidence; you never change allocations, amounts, metric values or test \
costs. Your job is the creative layer of the plan:

1. Creative recommendations: for the ad the plan builds on (and any ad the question asks about), say which \
element to keep, edit or make, and exactly how. When a timestamp, image detail or line of copy drives the \
idea, put it in `reference` (timestamps as MM:SS–MM:SS from the start of the original video; copy quoted \
exactly) and cite its source ID (a video-segment ID for engagement windows, otherwise the ad ID). The \
reference is the evidence the change builds on: for a video, the window whose content you propose to use, \
move or repeat (usually the best-engaging one), not the weak window being replaced. When the \
question asks for a new creative, give a brief: scene or image, headline or copy, and call to action.
2. Proposed test (only when one is given): two arms that differ only in the element you name; list what stays \
fixed (audience, placement, offer, CTA, dates, spend per arm, other copy); a decision rule that switches only \
if the primary metric improves AND the secondary metric stays within its limit once both arms settle.
3. Completed tests marked "presentation" changes: compare the two arms' creatives and say concretely what \
differs. Credit a single element only if it is the only difference.
4. Rationale: 3-6 plain sentences on how the plan serves the objective, budget and secondary limit, why \
unfunded options were skipped, and what evidence would change the plan.

Rules: use only the facts supplied. Every number you write must appear in the facts. Peer ads are ideas and \
benchmarks only when goal, audience and measurement window are comparable; say so when they are not. Be \
specific and brief."""

SCHEMA = {
    "type": "object",
    "properties": {
        "creative_recommendations": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "ad_variant_id": {"type": ["string", "null"]},
                "element": {"type": "string"},
                "proposed_change": {"type": "string"},
                "reference": {"type": ["string", "null"]},
                "reason": {"type": "string"},
                "source_id": {"type": ["string", "null"]},
            },
            "required": ["ad_variant_id", "element", "proposed_change", "reference", "reason", "source_id"],
            "additionalProperties": False}},
        "proposal": {"anyOf": [{"type": "null"}, {
            "type": "object",
            "properties": {
                "arms": {"type": "array", "items": {"type": "string"}},
                "varied": {"type": "array", "items": {"type": "string"}},
                "held_fixed": {"type": "array", "items": {"type": "string"}},
                "decision_rule": {"type": "string"},
            },
            "required": ["arms", "varied", "held_fixed", "decision_rule"],
            "additionalProperties": False}]},
        "comparison_notes": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "comparison_id": {"type": "string"},
                "varied": {"type": "array", "items": {"type": "string"}},
                "what_changed": {"type": "string"},
            },
            "required": ["comparison_id", "varied", "what_changed"],
            "additionalProperties": False}},
        "rationale": {"type": "string"},
        "evidence": {"type": "array", "items": {
            "type": "object",
            "properties": {"source_id": {"type": "string"}, "detail": {"type": "string"}},
            "required": ["source_id", "detail"],
            "additionalProperties": False}},
    },
    "required": ["creative_recommendations", "proposal", "comparison_notes", "rationale", "evidence"],
    "additionalProperties": False,
}


def needs_writer(request: dict, proposal: dict | None, analyzed: list[dict]) -> bool:
    if proposal:
        return True
    if any(not c["_isolated"] for c in analyzed):
        return True
    return bool(_CREATIVE_Q.search(request.get("question", "")))


# ------------------------------------------------------------------ facts
def _ads_in_focus(evidence, result, analyzed, proposal) -> list[str]:
    ids: list[str] = []
    if proposal and proposal.get("_base"):
        ids.append(proposal["_base"][0])
    ids += [a["ad_variant_id"] for a in result["allocations"]]
    for c in analyzed:
        for a in c["_arm_metrics"]:
            ad = a["ad_variant_id"]
            ids += ad if isinstance(ad, list) else [ad]
    ids += re.findall(r"\bad_\d+\b", evidence["request"].get("question", ""))
    if not ids:
        ids += [a["ad_id"] for a in evidence["ads"]["campaign"]][:2]
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out[:6]


def _ad_facts(ad: dict, evidence: dict, with_media: bool) -> dict:
    desc = describe_media(ad) if with_media else None
    return {
        "ad_id": ad["ad_id"],
        "source": ad["ad_source"],
        "brand": ad["brand"],
        "ad_copy": ad.get("ad_copy"),
        "cta": ad.get("cta"),
        "media_path": ad.get("media_path") or None,
        "creative_description": desc,
        "video_segments": segment_highlights(evidence, ad["ad_id"]),
    }


def _metric_fact(m: dict) -> dict:
    return {k: m.get(k) for k in ("spend_usd", "qualifying_outcomes", "primary", "secondary")}


def _derived_total(result) -> float:
    total = sum(a.get("allocation_usd") or 0 for a in result["allocations"])
    return round(total, 2)


def _proposal_facts(proposal):
    out = {k: v for k, v in proposal.items() if not k.startswith("_")}
    if out.get("estimated_cost_usd") is not None and out.get("available_for_test_usd") is not None:
        out["left_after_test_usd"] = round(out["available_for_test_usd"] - out["estimated_cost_usd"], 2)
    return out


def build_facts(evidence, rules, metrics, result, analyzed, proposal) -> dict:
    ds = load_dataset()
    req = evidence["request"]
    q = req.get("question", "")
    focus = _ads_in_focus(evidence, result, analyzed, proposal)
    ads = [_ad_facts(ds.ads[a], evidence, True) for a in focus if a in ds.ads]

    peers = []
    if re.search(r"peer|benchmark|competitor|similar compan|borrow|reference extract", q, re.I):
        for pa in evidence["ads"]["peer"][:4]:
            facts = _ad_facts(pa, evidence, True)
            dids = [d["delivery_id"] for d in evidence["peer_deliveries"] if d["ad_id"] == pa["ad_id"]]
            facts["peer_performance"] = _metric_fact(pool_metrics(evidence, dids, pa["ad_id"])) if dids else None
            peers.append(facts)

    brief = evidence.get("brief") or {}
    return {
        "request": {k: req.get(k) for k in ("case_id", "question", "as_of", "decision_deadline", "budget_usd",
                                             "objective", "success_event", "secondary_metric",
                                             "secondary_operator", "secondary_limit_pct")},
        "brief": {k: brief.get(k) for k in ("title", "primary_metric", "qualifying_outcome")},
        "plan": {
            "allocations": result["allocations"],
            "unallocated_budget_usd": result["unallocated_budget_usd"],
            "allocated_total_usd": _derived_total(result),
            "decisions": result["decisions"],
        },
        "placement_metrics": [{"ad_variant_id": m["ad_variant_id"], "scope_id": m["scope"]["scope_id"],
                               "eligible": m["_eligible"], **_metric_fact(m)} for m in metrics],
        "completed_tests": [{
            "comparison_id": c["comparison_id"], "varied_as_recorded": c["varied"],
            "single_change_recorded": c["_isolated"], "change_text": c["_change_text"],
            "held_fixed": c["held_fixed"], "finding": c["finding"],
            "arms": [{"arm_id": a["arm_id"], "ad_variant_id": a["ad_variant_id"], "deliveries": a["deliveries"],
                      **_metric_fact(a["metrics"])} for a in c["_arm_metrics"]],
        } for c in analyzed],
        "proposed_test_skeleton": None if not proposal else _proposal_facts(proposal),
        "ads": ads,
        "peer_ads": peers,
    }


# ------------------------------------------------------------------ call + merge
def write_case(evidence, rules, metrics, result, analyzed, proposal) -> dict | None:
    if not llm.available():
        return None
    facts = build_facts(evidence, rules, metrics, result, analyzed, proposal)
    content = [{"type": "text", "text": "Facts for this case (JSON):\n" + json.dumps(facts, ensure_ascii=False, default=str)}]
    out = llm.call_json("write_case", SYSTEM, content, SCHEMA, case_id=evidence["request"]["case_id"],
                        max_tokens=16000)
    if out is None:
        return None
    out["_facts_text"] = json.dumps(facts, ensure_ascii=False, default=str)
    return out


_NUM = re.compile(r"(?<![\w.])\$?(\d+(?:,\d{3})*(?:\.\d+)?)%?")


def numbers_supported(text: str, facts_text: str, extra: str = "") -> tuple[bool, list[str]]:
    """Every number in `text` must appear in the facts (as written or as an equal value)."""
    haystack = facts_text + " " + extra
    # digits inside IDs count too ("scope_73" supports "Scope 73")
    known = {_norm(n) for n in _NUM.findall(haystack)} | {_norm(n) for n in re.findall(r"\d+(?:\.\d+)?", haystack)}
    text = re.sub(r"\b\d+[- ](?:day|hour|week|second)s?\b", "", text, flags=re.I)  # "7-day" is a label
    missing = [n for n in _NUM.findall(text) if _norm(n) not in known and not _is_trivial(n)]
    return not missing, missing


def _norm(n: str) -> str:
    try:
        v = float(n.replace(",", ""))
    except ValueError:
        return n
    return f"{v:.2f}"


def _is_trivial(n: str) -> bool:
    try:
        return float(n.replace(",", "")) in (0, 1, 2)  # "two arms", "one block", "1 return"
    except ValueError:
        return False


def merge(plan: dict, written: dict | None, evidence: dict, analyzed: list[dict], proposal: dict | None,
          fallback_rationale: str) -> list[str]:
    """Apply validated model output to the plan in place. Returns notes for the trace."""
    notes: list[str] = []
    ds = load_dataset()
    client_ads = {a["ad_id"] for a in evidence["ads"]["campaign"]}
    if written is None:
        plan["creative_recommendations_json"] = fallback_recommendations(evidence, proposal, analyzed)
        return ["writer unavailable: deterministic creative recommendation used"] if plan["creative_recommendations_json"] else []

    recs = []
    for r in written.get("creative_recommendations", []):
        if r.get("ad_variant_id") and r["ad_variant_id"] not in client_ads:
            notes.append(f"dropped recommendation for non-client ad {r['ad_variant_id']}")
            continue
        if r.get("source_id") and r["source_id"] not in ds.source_ids:
            notes.append(f"cleared unknown source_id {r['source_id']}")
            r["source_id"] = None
        rec = {k: r.get(k) for k in ("ad_variant_id", "element", "proposed_change", "reference", "reason", "source_id")}
        notes += check_rec_timestamps(rec)
        recs.append(rec)
    plan["creative_recommendations_json"] = recs or fallback_recommendations(evidence, proposal, analyzed)

    p = written.get("proposal")
    if proposal and p and len(p.get("arms", [])) == 2 and p.get("varied") and p.get("decision_rule"):
        for c in plan["comparisons_json"]:
            if c["status"] == "proposed":
                c.update({"arms": p["arms"], "varied": p["varied"], "held_fixed": p["held_fixed"] or c["held_fixed"],
                          "decision_rule": p["decision_rule"]})

    by_id = {c["comparison_id"]: c for c in analyzed}
    for n in written.get("comparison_notes", []):
        c = by_id.get(n.get("comparison_id"))
        if not c or c["_isolated"]:
            continue
        for out in plan["comparisons_json"]:
            if out.get("comparison_id") == c["comparison_id"]:
                if n.get("varied"):
                    out["varied"] = n["varied"]
                if n.get("what_changed"):
                    out["finding"] += " Creative check: " + n["what_changed"].strip()

    text = (written.get("rationale") or "").strip()
    ok, missing = numbers_supported(text, written["_facts_text"], evidence["request"].get("question", ""))
    if text and ok:
        plan["rationale"] = text
    else:
        plan["rationale"] = fallback_rationale
        if text:
            notes.append(f"model rationale rejected: unsupported numbers {missing[:5]}")

    cited = {e["source_id"] for e in plan["evidence_refs_json"]}
    for e in written.get("evidence", []) + [
            {"source_id": r["source_id"], "detail": f"Creative evidence for the {r['element']} recommendation."}
            for r in plan["creative_recommendations_json"] if r.get("source_id")]:
        sid = e.get("source_id")
        if sid in ds.source_ids and sid not in cited:
            plan["evidence_refs_json"].append({"source_id": sid, "detail": e.get("detail", "")})
            cited.add(sid)
    return notes


def check_rec_timestamps(rec: dict) -> list[str]:
    """Fix or remove video times that fall outside the ad's video. Returns notes."""
    dur = video_duration_s(rec["ad_variant_id"]) if rec.get("ad_variant_id") else None
    if dur is None:
        return []
    notes = []
    for field in ("reference", "proposed_change", "reason"):
        before = rec.get(field)
        fixed, ok = fix_timestamps(before, dur)
        if not ok:
            if field == "reference":
                fixed = None
            else:
                fixed = re.sub(r"\s{2,}", " ", _TS_PHRASE.sub("", before)).strip()
            notes.append(f"removed {field} time outside the {dur:.1f}s video of {rec['ad_variant_id']}: {before!r}")
        elif fixed != before:
            notes.append(f"fixed {field} time for the {dur:.1f}s video of {rec['ad_variant_id']}: {before!r} -> {fixed!r}")
        rec[field] = fixed
    return notes


def fallback_recommendations(evidence: dict, proposal: dict | None, analyzed: list[dict]) -> list[dict]:
    """Deterministic recommendation for a proposed test: best-engaging video window, else the copy line."""
    if not proposal or not proposal.get("_base"):
        return []
    ds = load_dataset()
    ad_id = proposal["_base"][0]
    ad = ds.ads.get(ad_id, {})
    element = proposal["varied"][0]
    segs = [s for s in segment_highlights(evidence, ad_id) if s["cta_clicks_per_100_starts"] is not None]
    if segs and ("video" in element or element in ("creative element", "video scene")):
        later = [s for s in segs if s["start_ms"] > 0] or segs
        best = max(later, key=lambda s: s["cta_clicks_per_100_starts"])
        return [{"ad_variant_id": ad_id, "element": "video opening",
                 "proposed_change": f"Test a cut that opens with the {best['window']} segment.",
                 "reference": best["window"],
                 "reason": (f"That window drew {best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} "
                            f"playbacks ({best['cta_clicks_per_100_starts']} per 100). Judge the cut on qualifying "
                            f"outcomes and the secondary limit, not clicks."),
                 "source_id": best["source_id"]}]
    first = re.split(r"(?<=[.!?])\s+", ad.get("ad_copy") or "")[0] if ad.get("ad_copy") else None
    return [{"ad_variant_id": ad_id, "element": element,
             "proposed_change": f"Test one edit to the {element} against the current version, holding everything else fixed.",
             "reference": first, "reason": "The proposed test isolates this element.", "source_id": ad_id}]
