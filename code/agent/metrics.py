"""Metric engine: primary and secondary metrics per (ad, scope) from cutoff-applied evidence.

Rules (see docs/rules.md, verified on all 270 sample metric rows):
- One row per (campaign ad, scope). Deliveries of the same ad in the same scope are pooled:
  spend, outcome counts and secondary numerators/denominators are summed.
- Primary metric by objective:
    cost_per_outcome        spend / outcomes                     (USD, 2 dp)
    net_value               outcomes * (value - incentive) - spend (USD, 2 dp)
    max_confirmed_outcomes  outcomes                             (count)
- Secondary rate = numerator / denominator * 100 (percent, 2 dp); `meets_limit` applies the
  request operator and limit.
- Status: `confirmed` only when every pooled snapshot is confirmed. Any pending snapshot makes
  the row `pending`; a missing report, a zero denominator or a missing unit value makes it
  `unavailable`. Non-confirmed values are `null`, and so is `meets_limit`.
- Ineligible scopes are left out of decision metrics unless asked for (case_02).
"""
from __future__ import annotations

import math
from collections import defaultdict

from .tools import CONFIRMED, PENDING, UNAVAILABLE

PARTIAL_WINDOW = "partial_window"
PROJECTED = "projected"

UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}

_OPS = {
    "<=": lambda v, lim: v <= lim,
    "<": lambda v, lim: v < lim,
    ">=": lambda v, lim: v >= lim,
    ">": lambda v, lim: v > lim,
}


def _num(x) -> float | None:
    if x is None or x == "":
        return None
    return float(x)


def _clean(x: float | None) -> float | int | None:
    """Round to 2 dp; whole numbers become ints so JSON shows 10 rather than 10.0."""
    if x is None:
        return None
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def meets_limit(value: float | None, operator: str, limit: float | None) -> bool | None:
    if value is None or limit is None or operator not in _OPS:
        return None
    return _OPS[operator](value, limit)


def _pool_status(statuses: list[str]) -> str:
    if any(s == UNAVAILABLE for s in statuses):
        return UNAVAILABLE
    if any(s == PENDING for s in statuses):
        return PENDING
    return CONFIRMED


def primary_value(objective: str, spend: float, outcomes: int | None,
                  value_per_outcome: float | None = None, incentive_per_outcome: float = 0.0
                  ) -> tuple[float | int | None, str | None]:
    """Return (value, reason_if_unavailable) for confirmed outcome counts."""
    if outcomes is None:
        return None, "no confirmed outcome count"
    if objective == "cost_per_outcome":
        if outcomes == 0:
            return None, "zero confirmed outcomes (cost per outcome undefined)"
        return _clean(spend / outcomes), None
    if objective == "net_value":
        if value_per_outcome is None:
            return None, "no value per outcome available"
        return _clean(outcomes * (value_per_outcome - incentive_per_outcome) - spend), None
    if objective == "max_confirmed_outcomes":
        return outcomes, None
    return None, f"unknown objective {objective!r}"


def project_outcomes(quote_usd: float, hist_spend: float, hist_outcomes: int) -> int | None:
    """Whole outcomes a block would buy at the historical outcomes-per-dollar rate (rounded down)."""
    if not hist_spend or hist_outcomes is None:
        return None
    return math.floor(quote_usd / hist_spend * hist_outcomes + 1e-9)


def _request_terms(req: dict, value_per_outcome, incentive_per_outcome):
    if value_per_outcome is None:
        value_per_outcome = _num(req.get("outcome_value_usd"))
    if incentive_per_outcome is None:
        incentive_per_outcome = _num(req.get("incentive_cost_usd")) or 0.0
    return value_per_outcome, incentive_per_outcome


def pool_metrics(evidence: dict, delivery_ids: list[str], ad_id: str | None = None,
                 value_per_outcome: float | dict | None = None,
                 incentive_per_outcome: float | None = None) -> dict:
    """Pooled primary and secondary metrics over a set of deliveries (an (ad, scope) or an A/B arm)."""
    req = evidence["request"]
    objective = req["objective"]
    event = req["success_event"]
    operator = req["secondary_operator"]
    limit = _num(req["secondary_limit_pct"])
    value_per_outcome, incentive_per_outcome = _request_terms(req, value_per_outcome, incentive_per_outcome)

    dels = [evidence["per_delivery"][d]["delivery"] for d in delivery_ids]
    spend = round(sum(d["spend_usd"] for d in dels), 2)
    o_snaps = [evidence["per_delivery"][d]["outcomes"].get(event) for d in delivery_ids]
    s_snaps = [evidence["per_delivery"][d]["secondary"] for d in delivery_ids]

    # ---- primary
    o_status = _pool_status([s["status"] if s else UNAVAILABLE for s in o_snaps])
    outcomes = sum(s["row"]["count"] for s in o_snaps) if o_status == CONFIRMED else None
    vpo = value_per_outcome.get(ad_id) if isinstance(value_per_outcome, dict) else value_per_outcome
    p_val, p_reason = (None, None)
    if o_status == CONFIRMED:
        p_val, p_reason = primary_value(objective, spend, outcomes, vpo, incentive_per_outcome)
    elif o_status == UNAVAILABLE:
        p_reason = f"no {event} report at the cutoff"
    p_status = o_status if o_status != CONFIRMED else (CONFIRMED if p_val is not None else UNAVAILABLE)

    # ---- secondary
    s_status = _pool_status([s["status"] for s in s_snaps])
    s_val = num = den = None
    if s_status == CONFIRMED:
        num = sum(s["row"]["numerator"] for s in s_snaps)
        den = sum(s["row"]["denominator"] for s in s_snaps)
        if den:
            s_val = _clean(num / den * 100)
        else:
            s_status = UNAVAILABLE

    return {
        "spend_usd": _clean(spend),
        "qualifying_outcomes": outcomes,
        "primary": {
            "name": objective,
            "value": p_val,
            "unit": UNITS.get(objective, "USD"),
            "status": p_status,
        },
        "secondary": {
            "name": req["secondary_metric"],
            "value": s_val,
            "unit": "percent",
            "status": s_status,
            "operator": operator,
            "limit": _clean(limit),
            "meets_limit": meets_limit(s_val, operator, limit),
        },
        "_secondary_counts": (num, den),
        "_deliveries": list(delivery_ids),
        "_outcome_reports": [s["report_id"] for s in o_snaps if s and s["report_id"]],
        "_secondary_reports": [s["report_id"] for s in s_snaps if s["report_id"]],
        "_settles_on": sorted({s.get("settles_on") for s in o_snaps + s_snaps if s and s.get("settles_on")}),
        "_primary_reason": p_reason if p_status != CONFIRMED else None,
    }


def compute_metrics(evidence: dict, value_per_outcome: float | dict | None = None,
                    incentive_per_outcome: float | None = None,
                    include_ineligible: bool = False) -> list[dict]:
    """Decision-metric rows for every (campaign ad, scope) in the request's scopes.

    `value_per_outcome` may be a number or a {ad_id: value} map (from the question parser);
    it defaults to the request's `outcome_value_usd`. `incentive_per_outcome` defaults to
    the request's `incentive_cost_usd`.

    Each row follows the output contract; keys starting with `_` are internal evidence
    for traces, allocation and citations, and are stripped before writing.
    """
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for d in evidence["deliveries"]:
        groups[(d["ad_id"], d["scope_id"])].append(d["delivery_id"])

    rows = []
    for (ad_id, scope_id), dids in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        eligible = bool(scopes[scope_id]["eligible"])
        if not eligible and not include_ineligible:
            continue
        pooled = pool_metrics(evidence, dids, ad_id, value_per_outcome, incentive_per_outcome)
        row = {"ad_variant_id": ad_id, "scope": {"scope_id": scope_id}}
        row.update(pooled)
        row["_eligible"] = eligible
        rows.append(row)
    return rows


def public(row: dict) -> dict:
    """Drop internal `_` keys for the output CSV."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


def fundable(row: dict) -> bool:
    """Eligible, confirmed primary and a confirmed secondary that meets the limit."""
    return (row["_eligible"] and row["primary"]["status"] == CONFIRMED
            and row["secondary"]["status"] == CONFIRMED and row["secondary"]["meets_limit"] is True)
