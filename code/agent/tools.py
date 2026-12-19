"""Evidence-retrieval tools with the `as_of` cutoff applied.

Cutoff rules (see docs/rules.md):
- A record is visible only if its `reported_on` <= `as_of`.
- For each (delivery, event) or (delivery, metric), the latest visible snapshot wins.
- A visible snapshot with a NULL count/numerator is pending until `settles_on`.
- An ad limit applies when it is visible and its `effective_on` <= `as_of`; the latest
  applicable limit supersedes earlier ones. Visible limits that take effect later are
  reported as future windows, not used for today's booking.
- A completed A/B comparison is usable only when every arm's `reported_on` <= `as_of`.

Every tool call is recorded on the `Retrieval` object so it can be written to the trace.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .data import Dataset, load_dataset

CONFIRMED = "confirmed"
PENDING = "pending"
UNAVAILABLE = "unavailable"


def _visible(rows: list[dict], as_of: str, date_key: str = "reported_on") -> list[dict]:
    return [r for r in rows if r[date_key] <= as_of]


_NON_QUALIFYING = re.compile(r"\b(operational|dashboard|provisional)\b", re.IGNORECASE)


def is_non_qualifying(definition: str | None) -> bool:
    """True for exports that describe demand but are not the qualifying count."""
    return bool(definition and _NON_QUALIFYING.search(definition))


@dataclass
class Retrieval:
    """Cutoff-applied tool layer for one request, with a call log for traces."""

    request: dict
    ds: Dataset = field(default_factory=load_dataset)
    calls: list[dict] = field(default_factory=list)

    @property
    def as_of(self) -> str:
        return self.request["as_of"]

    def _log(self, tool: str, args: dict, result_ids: list[str]) -> None:
        self.calls.append({"tool": tool, "args": args, "returned": result_ids})

    # ----------------------------------------------------------------- briefs
    def get_brief(self) -> dict | None:
        cid = self.request["campaign_id"]
        brief = self.ds.briefs.get(cid)
        self._log("get_brief", {"campaign_id": cid}, [cid] if brief else [])
        return brief

    # ----------------------------------------------------------------- scopes
    def get_scopes(self) -> list[dict]:
        case_id = self.request["case_id"]
        scopes = sorted(self.ds.scopes_by_case.get(case_id, []), key=lambda s: s["scope_id"])
        self._log("get_scopes", {"case_id": case_id}, [s["scope_id"] for s in scopes])
        return scopes

    # -------------------------------------------------------------------- ads
    def get_ads(self) -> dict[str, list[dict]]:
        cid = self.request["campaign_id"]
        ads = self.ds.ads_by_campaign.get(cid, [])
        out = {
            "campaign": sorted((a for a in ads if a["ad_source"] == "campaign"), key=lambda a: a["ad_id"]),
            "peer": sorted((a for a in ads if a["ad_source"] == "peer"), key=lambda a: a["ad_id"]),
        }
        self._log("get_ads", {"campaign_id": cid}, [a["ad_id"] for a in out["campaign"] + out["peer"]])
        return out

    # ------------------------------------------------------------- deliveries
    def get_deliveries(self, scope_ids: list[str]) -> list[dict]:
        rows = [d for s in scope_ids for d in self.ds.deliveries_by_scope.get(s, [])]
        rows.sort(key=lambda d: d["delivery_id"])
        self._log("get_deliveries", {"scope_ids": scope_ids}, [d["delivery_id"] for d in rows])
        return rows

    def get_peer_deliveries(self, peer_ad_ids: list[str]) -> list[dict]:
        rows = [d for a in peer_ad_ids for d in self.ds.deliveries_by_ad.get(a, [])]
        rows.sort(key=lambda d: d["delivery_id"])
        self._log("get_peer_deliveries", {"ad_ids": peer_ad_ids}, [d["delivery_id"] for d in rows])
        return rows

    # --------------------------------------------------------------- outcomes
    def get_outcomes(self, delivery_id: str) -> dict[str, dict]:
        """Latest visible qualifying snapshot per event for one delivery.

        Operational / dashboard / provisional exports are not qualifying counts: they are
        kept under `context` and never replace a signed or final snapshot (case_164).
        """
        all_rows = self.ds.outcomes_by_delivery.get(delivery_id, [])
        visible = _visible(all_rows, self.as_of)
        out: dict[str, dict] = {}
        for event in sorted({r["event"] for r in all_rows}):
            ev_all = sorted((r for r in visible if r["event"] == event), key=lambda r: r["reported_on"])
            ev_vis = [r for r in ev_all if not is_non_qualifying(r.get("measurement_definition"))]
            context = [r["report_id"] for r in ev_all if is_non_qualifying(r.get("measurement_definition"))]
            later = [r["report_id"] for r in all_rows if r["event"] == event and r["reported_on"] > self.as_of]
            if not ev_vis:
                out[event] = _snapshot(None, UNAVAILABLE, later_ids=later)
                out[event]["context"] = context
                continue
            r = ev_vis[-1]
            status = CONFIRMED if r["count"] is not None else PENDING
            out[event] = _snapshot(r, status, later_ids=later, superseded=[x["report_id"] for x in ev_vis[:-1]])
            out[event]["context"] = context
        self._log("get_outcomes", {"delivery_id": delivery_id, "as_of": self.as_of},
                  [v["report_id"] for v in out.values() if v["report_id"]])
        return out

    def get_secondary(self, delivery_id: str, metric: str) -> dict:
        """Latest visible secondary snapshot for one delivery and metric."""
        all_rows = [r for r in self.ds.secondary_by_delivery.get(delivery_id, []) if r["metric"] == metric]
        vis = sorted(_visible(all_rows, self.as_of), key=lambda r: r["reported_on"])
        later = [r["report_id"] for r in all_rows if r["reported_on"] > self.as_of]
        if not vis:
            snap = _snapshot(None, UNAVAILABLE, later_ids=later)
        else:
            r = vis[-1]
            if r["numerator"] is None:
                status = PENDING
            elif not r["denominator"]:
                status = UNAVAILABLE
            else:
                status = CONFIRMED
            snap = _snapshot(r, status, later_ids=later, superseded=[x["report_id"] for x in vis[:-1]])
        self._log("get_secondary", {"delivery_id": delivery_id, "metric": metric, "as_of": self.as_of},
                  [snap["report_id"]] if snap["report_id"] else [])
        return snap

    # ---------------------------------------------------------------- limits
    def get_ad_limits(self, scope_id: str) -> dict[str, dict]:
        """Limit in force per ad for one scope, plus superseded and future windows."""
        rows = self.ds.limits_by_scope.get(scope_id, [])
        out: dict[str, dict] = {}
        for ad_id in sorted({r["ad_id"] for r in rows}):
            ad_rows = [r for r in rows if r["ad_id"] == ad_id]
            visible = _visible(ad_rows, self.as_of)
            applicable = sorted(
                (r for r in visible if r["effective_on"] <= self.as_of),
                key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]),
            )
            in_force = applicable[-1] if applicable else None
            out[ad_id] = {
                "in_force": in_force,
                "superseded": [r["limit_id"] for r in applicable[:-1]],
                "future": [r for r in visible if r["effective_on"] > self.as_of],
                "not_visible": [r["limit_id"] for r in ad_rows if r["reported_on"] > self.as_of],
            }
        self._log("get_ad_limits", {"scope_id": scope_id, "as_of": self.as_of},
                  [v["in_force"]["limit_id"] for v in out.values() if v["in_force"]])
        return out

    # -------------------------------------------------------------- A/B tests
    def get_ab_tests(self, delivery_ids: list[str]) -> list[dict]:
        """Completed comparisons touching these deliveries, visible at the cutoff."""
        comp_ids = sorted({r["comparison_id"] for d in delivery_ids for r in self.ds.ab_by_delivery.get(d, [])})
        out = []
        for cid in comp_ids:
            rows = self.ds.ab_by_comparison[cid]
            visible = all(r["reported_on"] <= self.as_of for r in rows)
            arms: dict[str, list[dict]] = {}
            for r in sorted(rows, key=lambda r: (r["arm_id"], r["delivery_id"])):
                arms.setdefault(r["arm_id"], []).append(r)
            out.append({
                "comparison_id": cid,
                "visible": visible,
                "reported_on": max(r["reported_on"] for r in rows),
                "arms": arms,
            })
        self._log("get_ab_tests", {"delivery_ids": delivery_ids, "as_of": self.as_of},
                  [c["comparison_id"] for c in out if c["visible"]])
        return out

    # --------------------------------------------------------- video segments
    def get_video_segments(self, delivery_id: str) -> list[dict]:
        rows = sorted(
            _visible(self.ds.segments_by_delivery.get(delivery_id, []), self.as_of),
            key=lambda r: r["segment_start_ms"],
        )
        self._log("get_video_segments", {"delivery_id": delivery_id, "as_of": self.as_of},
                  [r["segment_report_id"] for r in rows])
        return rows


def _snapshot(row: dict | None, status: str, later_ids=None, superseded=None) -> dict:
    snap = {
        "report_id": row["report_id"] if row else None,
        "status": status,
        "row": row,
        "superseded": superseded or [],
        "after_cutoff": later_ids or [],
    }
    if row is not None:
        snap["settles_on"] = row.get("settles_on")
    return snap


def retrieve_case(request: dict, ds: Dataset | None = None) -> dict:
    """Run every retrieval tool for one request and return the evidence bundle."""
    rt = Retrieval(request, ds or load_dataset())
    brief = rt.get_brief()
    scopes = rt.get_scopes()
    ads = rt.get_ads()
    scope_ids = [s["scope_id"] for s in scopes]
    deliveries = rt.get_deliveries(scope_ids)
    peer_deliveries = rt.get_peer_deliveries([a["ad_id"] for a in ads["peer"]])

    metric = request["secondary_metric"]
    per_delivery = {}
    for d in deliveries + peer_deliveries:
        did = d["delivery_id"]
        per_delivery[did] = {
            "delivery": d,
            "outcomes": rt.get_outcomes(did),
            "secondary": rt.get_secondary(did, metric),
            "segments": rt.get_video_segments(did),
        }

    limits = {sid: rt.get_ad_limits(sid) for sid in scope_ids}
    ab_tests = rt.get_ab_tests([d["delivery_id"] for d in deliveries + peer_deliveries])

    return {
        "request": request,
        "brief": brief,
        "scopes": scopes,
        "ads": ads,
        "deliveries": deliveries,
        "peer_deliveries": peer_deliveries,
        "per_delivery": per_delivery,
        "limits": limits,
        "ab_tests": ab_tests,
        "tool_calls": rt.calls,
    }
