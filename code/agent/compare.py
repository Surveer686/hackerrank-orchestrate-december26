"""Completed A/B analysis and proposed-test design.

Analyzed comparisons (see docs/rules.md):
- Every comparison whose arms are all reported by `as_of` is analyzed with its recorded
  comparison and arm IDs (case_01, case_32).
- An arm's deliveries are pooled when they are batches of the same assignment roster
  ("Second treatment delivery", "randomized share ... multiple deliveries"). A "Refill delivery ...
  recorded separately" is reported but kept out of the pooled arm result.
- `varied` comes from the recorded changed element; a specific element gets credit only when it
  is the single recorded change. Several changes (or a flagged CTA/language/edition difference)
  mean the result compares whole ads.

Proposed tests are designed when the question asks for one. The deterministic design names the
base ad, what changes, what stays fixed, the switching rule on the primary and secondary metric, and
feasibility when the question prices the test (cost of both arms plus fees vs. the balance left
after the rollout). Phase 5 replaces the generic element with the creative detail and timestamp.
"""
from __future__ import annotations

import re

from .metrics import _clean, pool_metrics

# ------------------------------------------------------------------ analyzed tests
_SEPARATE = re.compile(r"Refill delivery|recorded separately from the main panel", re.I)
_MULTI_CHANGE = re.compile(
    r"\bin both\b|\balso reports\b|\bdifferent languages\b|\bdifferent advertised\b|\band featured\b"
    r"|\bboth (?:the )?\w+ and\b", re.I)
_VERIFY = re.compile(r"\bUse the (?:served )?ad catalog\b[^.]*\.", re.I)
# Sentences that describe the control rather than the change; quoted text may contain full stops.
_DESCRIPTIVE = re.compile(r"(?:The caption opens with|The button reads)\s*[“\"][^”\"]*[”\"]\.?", re.I)
_HELD_SPLIT = re.compile(r",\s*(?:and\s+)?|\s+and\s+")

OBJECTIVE_PHRASE = {
    "cost_per_outcome": "cost per qualifying outcome",
    "net_value": "net value",
    "max_confirmed_outcomes": "confirmed qualifying outcomes",
}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text or "") if s.strip()]


_CHANGE = re.compile(r"\bchanged\b|\bAdded\b|\badds\b|language from|\bdiffer|\bdifferent\b", re.I)
_CAPTION = re.compile(r"The caption opens with\s*[“\"]([^”\"]*)[”\"]", re.I)


def _varied(changed_texts: list[str]) -> tuple[list[str], bool, str]:
    """(varied list, isolated?, raw change text) from the arms' changed_element fields.

    Each recorded change sentence is one varied item. A single element gets credit only when
    exactly one change is recorded and it is concrete (not "changed the presentation", which
    has to be verified from the creative, and not a change "in both" X and Y).
    """
    items: list[str] = []
    treatment_caption = None
    for text in changed_texts:
        if re.search(r"\btreatment\b", text, re.I) and not re.search(r"\bcontrol\b", text, re.I):
            m = _CAPTION.search(text)
            if m:
                treatment_caption = m.group(1).strip()
        clean = _DESCRIPTIVE.sub("", _VERIFY.sub("", text))
        for s in _sentences(clean):
            if re.match(r"This is the |Arm B contains|The ad has no CTA|The incumbent retains", s):
                continue
            if _CHANGE.search(s) and s.rstrip(".") not in items:
                items.append(s.rstrip("."))
    if not items:
        return ["creative (not recorded)"], False, ""
    change = ". ".join(items) + "."
    varied: list[str] = []
    for it in items:
        m = re.search(r"changed in both ([\w\s]+?) and ([\w\s]+)$", it)
        if m:
            varied += [m.group(1).strip(), m.group(2).strip()]
        elif it.startswith("Added an opening line") and treatment_caption:
            varied.append(f"added opening line “{treatment_caption}”")
        else:
            varied.append(it)
    vague = any("presentation" in v.lower() for v in varied)
    isolated = len(varied) == 1 and not vague and not _MULTI_CHANGE.search(change)
    return varied, isolated, change


def _held_fixed(texts: list[str]) -> list[str]:
    text = texts[0] if texts else ""
    items: list[str] = []
    for s in _sentences(text):
        m = (re.search(r"shared (.+?)\.?$", s) or re.search(r"Design controls and observed settings:\s*(.+?)\.?$", s)
             or re.search(r"^Same (.+?)\.?$", s))
        if m:
            items += [x.strip(" .") for x in _HELD_SPLIT.split(m.group(1)) if x.strip(" .")]
        elif re.search(r"held fixed", s, re.I):
            items += [x.strip(" .") for x in _HELD_SPLIT.split(re.sub(r"\s*held fixed\.?", "", s, flags=re.I)) if x.strip(" .")]
    seen, out = set(), []
    for x in items:
        if x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


def _fmt_primary(objective: str, m: dict) -> str:
    p = m["primary"]
    if p["status"] != "confirmed":
        why = f": {m['_primary_reason']}" if m.get("_primary_reason") else ""
        return f"{OBJECTIVE_PHRASE[objective]} {p['status']}{why}"
    if objective == "cost_per_outcome":
        return f"${p['value']:g} per outcome ({m['qualifying_outcomes']} outcomes on ${m['spend_usd']:g})"
    if objective == "net_value":
        return f"net value ${p['value']:g} ({m['qualifying_outcomes']} outcomes on ${m['spend_usd']:g})"
    return f"{p['value']} confirmed outcomes on ${m['spend_usd']:g}"


def _fmt_secondary(m: dict) -> str:
    s = m["secondary"]
    if s["status"] != "confirmed":
        return f"{s['name']} {s['status']}"
    num, den = m["_secondary_counts"]
    verdict = "meets" if s["meets_limit"] else "misses"
    return f"{s['name']} {s['value']:g}% ({num}/{den}), {verdict} the {s['operator']} {s['limit']:g}% limit"


def analyze_tests(evidence: dict, value_per_outcome=None) -> list[dict]:
    req = evidence["request"]
    objective = req["objective"]
    out = []
    for comp in evidence["ab_tests"]:
        if not comp["visible"]:
            continue
        arm_ids = sorted(comp["arms"])
        arm_results, excluded = [], []
        for arm_id in arm_ids:
            rows = comp["arms"][arm_id]
            kept = [r["delivery_id"] for r in rows if not _SEPARATE.search(r["assignment_method"])]
            dropped = [r["delivery_id"] for r in rows if _SEPARATE.search(r["assignment_method"])]
            excluded += [(arm_id, d) for d in dropped]
            ads = sorted({evidence["per_delivery"][d]["delivery"]["ad_id"] for d in kept or [r["delivery_id"] for r in rows]})
            m = pool_metrics(evidence, kept, ads[0] if len(ads) == 1 else None, value_per_outcome)
            arm_results.append({"arm_id": arm_id, "ad_variant_id": ads[0] if len(ads) == 1 else ads,
                                "deliveries": kept, "excluded_deliveries": dropped, "metrics": m})

        changed = [r["changed_element"] for a in arm_ids for r in comp["arms"][a]]
        varied, isolated, change_text = _varied(changed)
        held = _held_fixed([r["held_fixed"] for a in arm_ids for r in comp["arms"][a]])

        parts = []
        for a in arm_results:
            pooled = f" pooled over {', '.join(a['deliveries'])}" if len(a["deliveries"]) > 1 else ""
            parts.append(f"{a['arm_id']} ({a['ad_variant_id']}{pooled}): {_fmt_primary(objective, a['metrics'])}; "
                         f"{_fmt_secondary(a['metrics'])}.")
        for arm_id, d in excluded:
            parts.append(f"{d} in {arm_id} is a refill recorded separately from the assigned panel, so it is not pooled.")
        winner = _winner(objective, arm_results)
        if winner:
            parts.append(winner)
        pending = [a["arm_id"] for a in arm_results
                   if "pending" in (a["metrics"]["primary"]["status"], a["metrics"]["secondary"]["status"])]
        if pending:
            parts.append(f"Pending at the cutoff: {', '.join(pending)}.")
        if re.search(r"language", change_text, re.I):
            scopes = {s["scope_id"]: s for s in evidence["scopes"]}
            langs = sorted({scopes[evidence["per_delivery"][d]["delivery"]["scope_id"]].get("language") or "unrecorded"
                            for a in arm_results for d in a["deliveries"]})
            parts.append(f"Copy language changed; the audience language setting in the tested scope is {', '.join(langs)}.")
        parts.append("The comparison isolates this one change, so it can take the credit." if isolated else
                     "More than one element differs (or the change must be verified from the creative), so the "
                     "result compares the full ads rather than crediting a single element.")

        out.append({
            "status": "analyzed",
            "comparison_id": comp["comparison_id"],
            "arms": arm_ids,
            "varied": varied,
            "held_fixed": held,
            "finding": " ".join(parts),
            "arm_results": [_public_arm(a) for a in arm_results],
            "_isolated": isolated,
            "_change_text": change_text,
            "_arm_metrics": arm_results,
        })
    return out


def _public_arm(a: dict) -> dict:
    m = a["metrics"]
    return {
        "arm_id": a["arm_id"],
        "ad_variant_id": a["ad_variant_id"],
        "deliveries": a["deliveries"],
        "spend_usd": m["spend_usd"],
        "qualifying_outcomes": m["qualifying_outcomes"],
        "primary": m["primary"],
        "secondary": m["secondary"],
    }


def _winner(objective: str, arms: list[dict]) -> str | None:
    ok = [a for a in arms if a["metrics"]["primary"]["status"] == "confirmed"]
    if len(ok) < 2:
        return None
    key = (lambda a: a["metrics"]["primary"]["value"]) if objective == "cost_per_outcome" else \
          (lambda a: -a["metrics"]["primary"]["value"])
    best = sorted(ok, key=key)[0]
    passing = [a["arm_id"] for a in arms if a["metrics"]["secondary"]["meets_limit"] is True]
    msg = f"{best['arm_id']} leads on the primary metric"
    if best["arm_id"] not in passing:
        msg += " but does not meet the secondary limit"
    return msg + (f"; arms meeting the secondary limit: {', '.join(passing)}." if passing else "; no arm meets the secondary limit.")


# ------------------------------------------------------------------ proposed tests
_PROPOSE = re.compile(
    r"(propos|draft|sketch|specify|recommend|design|give|write)[^.?]*\b(test|follow-up|experiment|comparison)\b"
    r"|justify switching|would change the plan", re.I)
_PER_ARM = re.compile(r"\$(\d+(?:\.\d+)?)(?: of media)?(?:-| )per(?:-| )arm|\$(\d+(?:\.\d+)?) of media for each arm", re.I)
_FEE = re.compile(r"one-time \$(\d+(?:\.\d+)?) (?:setup )?fee|\$(\d+(?:\.\d+)?) one-time fee", re.I)
_ELEMENTS = [
    (r"opening|first scene|opening shot|first seconds", "video opening"),
    (r"language|Marathi|Hindi|Spanish|French", "copy language"),
    (r"headline|sentence|copy|caption|message|line|wording|instruction", "copy line"),
    (r"\bCTA\b|call to action|button", "CTA"),
    (r"image|still|photo|visual|render|cup", "image"),
    (r"video|cut|scene|timestamp", "video scene"),
]


def wants_proposal(request: dict) -> bool:
    return bool(_PROPOSE.search(request.get("question", "")))


def test_prices(request: dict) -> dict | None:
    q = request.get("question", "")
    m = _PER_ARM.search(q)
    if not m:
        return None
    per_arm = float(m.group(1) or m.group(2))
    f = _FEE.search(q)
    fee = float(f.group(1) or f.group(2)) if f else 0.0
    return {"per_arm_usd": per_arm, "fee_usd": fee}


def _element(question: str) -> str:
    for pat, name in _ELEMENTS:
        if re.search(pat, question, re.I):
            return name
    return "creative element"


def propose_test(evidence: dict, allocation: dict, metrics: list[dict], analyzed: list[dict]) -> dict | None:
    req = evidence["request"]
    if not wants_proposal(req):
        return None
    base = _base_ad(allocation, metrics, analyzed, req["objective"])
    element = _element(req["question"])
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    market = None
    if base and base[1] in scopes:
        s = scopes[base[1]]
        market = s.get("region") or s["country"]
    ad = base[0] if base else "the current ad"

    held = [f"{market} audience" if market else "audience", "placement", "offer", "delivery dates", "spend per arm"]
    if element != "CTA":
        held.insert(2, "CTA")
    if element not in ("copy line", "copy language"):
        held.insert(2, "copy")
    held = [h for h in held if element.split()[0] not in h]

    op, lim = req["secondary_operator"], _clean(float(req["secondary_limit_pct"]))
    better = {"cost_per_outcome": "lowers cost per qualifying outcome",
              "net_value": "raises net value per dollar",
              "max_confirmed_outcomes": "delivers more confirmed qualifying outcomes per dollar"}[req["objective"]]
    rule = (f"Split the eligible audience at random. Switch to the edit if it {better} and "
            f"{req['secondary_metric'].replace('_', ' ')} stays {_op_words(op)} {lim}% once both arms settle; "
            f"otherwise keep the current {element}.")

    proposal = {
        "status": "proposed",
        "comparison_id": None,
        "arms": [f"current {ad} {element}", f"{ad} with the edited {element}"],
        "varied": [element],
        "held_fixed": held,
        "decision_rule": rule,
        "_base": base,
    }
    prices = test_prices(req)
    if prices:
        est = _clean(2 * prices["per_arm_usd"] + prices["fee_usd"])
        avail = allocation["unallocated_budget_usd"]
        proposal["estimated_cost_usd"] = est
        proposal["available_for_test_usd"] = avail
        proposal["fits_budget"] = bool(avail is not None and avail + 1e-9 >= est)
        proposal["per_arm_minimum_usd"] = _clean(prices["per_arm_usd"])
        if prices["fee_usd"]:
            proposal["setup_fee_usd"] = _clean(prices["fee_usd"])
        affordable = max(0.0, (avail - prices["fee_usd"]) / 2) if avail is not None else None
        proposal["affordable_per_arm_usd"] = _clean(affordable)
        if not proposal["fits_budget"]:
            proposal["shortfall_usd"] = _clean(est - avail)
    return proposal


def _op_words(op: str) -> str:
    return {"<=": "at or below", "<": "below", ">=": "at or above", ">": "above"}.get(op, op)


def _base_ad(allocation, metrics, analyzed, objective):
    """The ad the test should build on: the top funded ad, else the best passing ad, else a test arm."""
    if allocation["allocations"]:
        a = max(allocation["allocations"], key=lambda x: x["allocation_usd"])
        return a["ad_variant_id"], a["scope"]["scope_id"]
    passing = [m for m in metrics if m["_eligible"] and m["primary"]["status"] == "confirmed"
               and m["secondary"]["meets_limit"] is True]
    if passing:
        key = (lambda m: m["primary"]["value"]) if objective == "cost_per_outcome" else (lambda m: -m["primary"]["value"])
        m = sorted(passing, key=key)[0]
        return m["ad_variant_id"], m["scope"]["scope_id"]
    for c in analyzed:
        arm = c["_arm_metrics"][-1]
        ad = arm["ad_variant_id"] if isinstance(arm["ad_variant_id"], str) else arm["ad_variant_id"][0]
        return ad, None
    eligible = [m for m in metrics if m["_eligible"]]
    if eligible:
        return eligible[0]["ad_variant_id"], eligible[0]["scope"]["scope_id"]
    return None


def public_comparison(c: dict) -> dict:
    return {k: v for k, v in c.items() if not k.startswith("_")}
