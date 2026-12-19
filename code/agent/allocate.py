"""Allocation optimizer: turn decision metrics into funded placements.

Rules (see docs/rules.md; 37/37 sample allocations match):
- Candidates are fundable rows: eligible scope, confirmed primary, confirmed secondary that
  meets the limit, and (when the question asks for it) at least N confirmed outcomes.
- Ranking is global across scopes (case_17):
    cost_per_outcome        lowest cost first
    net_value               highest net value per historical dollar (case_12)
    max_confirmed_outcomes  most outcomes per historical dollar
- Amount = min(scope room left, in-force ad limit, budget left), whole dollars. The scope cap
  is shared by all ads in the scope; an ad limit caps only that ad (case_16). A $0 limit is a
  hard stop. Budget nobody can absorb stays unallocated.
- Block mode (question: "Book at most one complete block" / "full-budget alternatives"):
  each block is all-or-nothing at its signed price. Outcomes are projected as
  floor(price / historical spend x historical outcomes); the single best block is booked, and
  for net value only when it is positive.
"""
from __future__ import annotations

import math
import re

from .metrics import PROJECTED, _clean, fundable, project_outcomes

# ------------------------------------------------------------------ parsing helpers
_MIN_OUTCOMES = re.compile(r"at least (\d+) confirmed outcomes", re.I)
_BLOCK_MODE = re.compile(r"at most one complete block|full-budget alternatives|Use at most one", re.I)
_POSITIVE_NET = re.compile(r"leave the budget unallocated if neither offers positive net value", re.I)
_Q_VALUE = re.compile(r"\$(\d+(?:\.\d+)?)[^$]*?\b(ad_\d+)")
_Q_EFFECTIVE = re.compile(r"effective on (\d{4}-\d{2}-\d{2})", re.I)
_L_CONTRIB = re.compile(r"Contribution is \$(\d+(?:\.\d+)?) per qualifying", re.I)
_L_INDIVISIBLE = re.compile(r"indivisible|No partial placement|for this full \$\d", re.I)


def parse_question_rules(request: dict) -> dict:
    """Deterministic rules stated in the question text (the Phase 5 parser extends this)."""
    q = request.get("question", "")
    m = _MIN_OUTCOMES.search(q)
    values: dict[str, float] = {}
    if request["objective"] == "net_value" and not request.get("outcome_value_usd"):
        eff = _Q_EFFECTIVE.search(q)
        if not eff or eff.group(1) <= request["as_of"]:
            for amount, ad in _Q_VALUE.findall(q):
                values.setdefault(ad, float(amount))
    return {
        "min_outcomes": int(m.group(1)) if m else None,
        "block_mode": bool(_BLOCK_MODE.search(q)),
        "require_positive_net": bool(_POSITIVE_NET.search(q)),
        "value_per_outcome": values,
    }


def limit_terms(limit_row: dict | None) -> dict:
    """Terms carried in an in-force ad limit's reason text."""
    if not limit_row:
        return {"max_spend_usd": None, "contribution": None, "indivisible": False, "limit_id": None}
    reason = limit_row.get("reason") or ""
    c = _L_CONTRIB.search(reason)
    return {
        "max_spend_usd": limit_row["max_spend_usd"],
        "contribution": float(c.group(1)) if c else None,
        "indivisible": bool(_L_INDIVISIBLE.search(reason)),
        "limit_id": limit_row["limit_id"],
    }


def value_map(evidence: dict, rules: dict) -> dict[str, float] | None:
    """Per-ad value per outcome from the question or signed limit terms, if any."""
    values = dict(rules["value_per_outcome"])
    for by_ad in evidence["limits"].values():
        for ad, lim in by_ad.items():
            t = limit_terms(lim["in_force"])
            if t["contribution"] is not None:
                values.setdefault(ad, t["contribution"])
    return values or None


# ------------------------------------------------------------------ ranking
def _rank_key(row: dict, objective: str):
    p = row["primary"]["value"]
    spend = row["spend_usd"] or 0
    if objective == "cost_per_outcome":
        score = p
    elif objective in ("net_value", "max_confirmed_outcomes"):
        score = -(p / spend) if spend else -p
    else:
        score = 0
    # tie-breaks: lower secondary rate, then stable ids
    sec = row["secondary"]["value"] if row["secondary"]["value"] is not None else math.inf
    return (score, sec, row["scope"]["scope_id"], row["ad_variant_id"])


def _scope_cap(scope: dict) -> float:
    """An eligible scope with no recorded cap is limited only by ad limits and budget."""
    return math.inf if scope["max_spend_usd"] is None else float(scope["max_spend_usd"])


def _ad_limit(evidence: dict, scope_id: str, ad_id: str) -> dict:
    lim = evidence["limits"].get(scope_id, {}).get(ad_id)
    return limit_terms(lim["in_force"] if lim else None)


# ------------------------------------------------------------------ main entry
def allocate(evidence: dict, metrics: list[dict], rules: dict) -> dict:
    """Return {"allocations", "unallocated_budget_usd", "decisions"} for one request.

    `decisions` explains every candidate (funded, skipped and why) for traces and rationale.
    """
    req = evidence["request"]
    budget = float(req["budget_usd"] or 0)
    objective = req["objective"]
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    decisions: list[dict] = []

    candidates = []
    for m in metrics:
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        why = None
        if not m["_eligible"]:
            why = "scope not eligible"
        elif m["primary"]["status"] != "confirmed":
            why = f"primary {m['primary']['status']}" + (f" ({m['_primary_reason']})" if m.get("_primary_reason") else "")
        elif m["secondary"]["status"] != "confirmed":
            why = f"secondary {m['secondary']['status']}"
        elif m["secondary"]["meets_limit"] is not True:
            why = f"secondary {m['secondary']['value']}% misses the {m['secondary']['operator']} {m['secondary']['limit']}% limit"
        elif rules["min_outcomes"] and (m["qualifying_outcomes"] or 0) < rules["min_outcomes"]:
            why = f"{m['qualifying_outcomes']} confirmed outcomes, below the required {rules['min_outcomes']}"
        if why:
            decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": 0, "reason": why})
        else:
            assert fundable(m)
            candidates.append(m)

    if rules["block_mode"]:
        allocations = _allocate_block(evidence, candidates, rules, budget, scopes, decisions)
    else:
        allocations = _allocate_greedy(evidence, candidates, objective, budget, scopes, decisions)

    spent = sum(a["allocation_usd"] for a in allocations)
    return {
        "allocations": allocations,
        "unallocated_budget_usd": _clean(budget - spent),
        "decisions": decisions,
    }


def _allocate_greedy(evidence, candidates, objective, budget, scopes, decisions) -> list[dict]:
    left = budget
    room = {sid: _scope_cap(s) for sid, s in scopes.items()}
    out = []
    for m in sorted(candidates, key=lambda r: _rank_key(r, objective)):
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        lim = _ad_limit(evidence, sid, ad)
        cap = room[sid]
        if lim["max_spend_usd"] is not None:
            cap = min(cap, lim["max_spend_usd"])
        amount = math.floor(min(cap, left) + 1e-9)
        if lim["indivisible"] and lim["max_spend_usd"] is not None and amount < lim["max_spend_usd"]:
            amount = 0  # an indivisible booking cannot be partly bought
        if amount <= 0:
            if lim["max_spend_usd"] == 0:
                reason = f"ad limit {lim['limit_id']} is $0"
            elif scopes[sid]["max_spend_usd"] == 0:
                reason = "scope cap is $0"
            elif room[sid] <= 0:
                reason = "scope cap already used"
            elif left <= 0:
                reason = "budget exhausted"
            else:
                reason = "indivisible booking does not fit"
            decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": 0, "reason": reason})
            continue
        out.append({"ad_variant_id": ad, "scope": {"scope_id": sid}, "allocation_usd": amount})
        left -= amount
        room[sid] -= amount
        caps = [f"scope cap {scopes[sid]['max_spend_usd']:g}" if scopes[sid]["max_spend_usd"] is not None else "no scope cap"]
        if lim["max_spend_usd"] is not None:
            caps.append(f"ad limit {lim['limit_id']} {lim['max_spend_usd']:g}")
        decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": amount,
                          "reason": "funded in rank order; " + ", ".join(caps),
                          "limit_id": lim["limit_id"]})
    return out


def _allocate_block(evidence, candidates, rules, budget, scopes, decisions) -> list[dict]:
    req = evidence["request"]
    objective = req["objective"]
    incentive = float(req.get("incentive_cost_usd") or 0)
    values = value_map(evidence, rules) or {}
    options = []
    for m in candidates:
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        lim = _ad_limit(evidence, sid, ad)
        price = lim["max_spend_usd"]
        if price is None or price <= 0:
            decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": 0, "reason": "no signed block price"})
            continue
        if price > budget + 1e-9 or price > _scope_cap(scopes[sid]) + 1e-9:
            decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": 0,
                              "reason": f"block price {price:g} exceeds budget or scope cap"})
            continue
        n = project_outcomes(price, m["spend_usd"], m["qualifying_outcomes"])
        if objective == "net_value":
            v = values.get(ad)
            if v is None:
                decisions.append({"ad_variant_id": ad, "scope_id": sid, "funded": 0, "reason": "no contribution terms"})
                continue
            score = n * (v - incentive) - price
        elif objective == "cost_per_outcome":
            score = -(price / n) if n else -math.inf
        else:
            score = n
        projected = _clean(score) if objective != "cost_per_outcome" else (_clean(price / n) if n else None)
        m["_projection"] = {"price_usd": price, "projected_outcomes": n, "value": projected,
                            "status": PROJECTED, "limit_id": lim["limit_id"]}
        options.append((score, m, price, n))

    if not options:
        return []
    options.sort(key=lambda o: (-o[0], o[1]["scope"]["scope_id"], o[1]["ad_variant_id"]))
    best_score, best, price, n = options[0]
    for score, m, p, k in options[1:]:
        decisions.append({"ad_variant_id": m["ad_variant_id"], "scope_id": m["scope"]["scope_id"], "funded": 0,
                          "reason": f"block projects {m['_projection']['value']} vs {best['_projection']['value']} for the chosen block"})
    if objective == "net_value" and best_score <= 0:  # never book a block that loses money
        decisions.append({"ad_variant_id": best["ad_variant_id"], "scope_id": best["scope"]["scope_id"], "funded": 0,
                          "reason": f"best block net value {best_score:.2f} is not positive"})
        return []
    amount = _clean(price)
    decisions.append({"ad_variant_id": best["ad_variant_id"], "scope_id": best["scope"]["scope_id"], "funded": amount,
                      "reason": f"best single block: {n} projected outcomes for ${price:g}",
                      "limit_id": best["_projection"]["limit_id"]})
    return [{"ad_variant_id": best["ad_variant_id"], "scope": {"scope_id": best["scope"]["scope_id"]},
             "allocation_usd": amount}]
