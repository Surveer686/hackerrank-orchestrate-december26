"""Read-only access to the kickoff dataset.

All tables are small (a few thousand rows), so they are loaded once into memory and
indexed by the keys the tools need. Nothing here applies the `as_of` cutoff; that is
done in `agent.tools`.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from . import config

TABLES = {
    "case_scopes": "case_scopes",
    "ad_limits": "ad_limits",
    "ads": "ads",
    "delivery_report": "delivery_report",
    "outcome_reports": "outcome_reports",
    "secondary_reports": "secondary_reports",
    "ab_tests": "ab_tests",
    "video_segment_metrics": "video_segment_metrics",
}


def _read_table(db_path: Path, table: str) -> list[dict]:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


_BRIEF_FIELD = re.compile(r"^- \*\*(?P<key>[^*]+)\*\*\s*(?P<value>.*)$")


def parse_brief(path: Path) -> dict:
    """Parse a campaign brief markdown file into fields plus the raw text."""
    text = path.read_text(encoding="utf-8")
    fields: dict[str, str] = {}
    title = ""
    for line in text.splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        m = _BRIEF_FIELD.match(line.strip())
        if m:
            fields[m.group("key").strip().lower()] = m.group("value").strip()
    campaign_id = fields.get("campaign id", "").strip("` ")

    def _usd(key: str) -> float | None:
        m = re.search(r"USD\s*([\d,]+(?:\.\d+)?)", fields.get(key, ""))
        return float(m.group(1).replace(",", "")) if m else None

    return {
        "source_id": campaign_id,
        "campaign_id": campaign_id,
        "path": path.relative_to(config.DATASET_DIR).as_posix(),
        "title": title,
        "total_budget_usd": _usd("total budget"),
        "testing_allowance_usd": _usd("testing allowance"),
        "decision_deadline": fields.get("decision deadline"),
        "primary_metric": fields.get("primary metric"),
        "qualifying_outcome": fields.get("qualifying outcome"),
        "text": text,
    }


class Dataset:
    """In-memory, indexed copy of every kickoff table and brief."""

    def __init__(self, dataset_dir: Path | None = None):
        self.dir = Path(dataset_dir or config.DATASET_DIR)
        t = {name: _read_table(self.dir / f"{db}.sqlite", name) for name, db in TABLES.items()}

        self.scopes = {r["scope_id"]: r for r in t["case_scopes"]}
        self.scopes_by_case: dict[str, list[dict]] = defaultdict(list)
        for r in t["case_scopes"]:
            if r["case_id"]:
                self.scopes_by_case[r["case_id"]].append(r)

        self.ads = {r["ad_id"]: r for r in t["ads"]}
        self.ads_by_campaign: dict[str, list[dict]] = defaultdict(list)
        for r in t["ads"]:
            self.ads_by_campaign[r["campaign_id"]].append(r)

        self.deliveries = {r["delivery_id"]: r for r in t["delivery_report"]}
        self.deliveries_by_scope: dict[str, list[dict]] = defaultdict(list)
        self.deliveries_by_ad: dict[str, list[dict]] = defaultdict(list)
        for r in t["delivery_report"]:
            self.deliveries_by_scope[r["scope_id"]].append(r)
            self.deliveries_by_ad[r["ad_id"]].append(r)

        self.outcomes_by_delivery = _group(t["outcome_reports"], "delivery_id")
        self.secondary_by_delivery = _group(t["secondary_reports"], "delivery_id")
        self.segments_by_delivery = _group(t["video_segment_metrics"], "delivery_id")
        self.limits_by_scope = _group(t["ad_limits"], "scope_id")
        self.ab_by_delivery = _group(t["ab_tests"], "delivery_id")
        self.ab_by_comparison = _group(t["ab_tests"], "comparison_id")

        self.briefs: dict[str, dict] = {}
        for path in sorted((self.dir / "campaign_briefs").glob("*.md")):
            brief = parse_brief(path)
            self.briefs[brief["campaign_id"]] = brief

        # Every ID a plan may cite, for evidence validation.
        self.source_ids: set[str] = set(self.scopes) | set(self.ads) | set(self.deliveries) | set(self.briefs)
        for rows, key in (
            (t["outcome_reports"], "report_id"),
            (t["secondary_reports"], "report_id"),
            (t["video_segment_metrics"], "segment_report_id"),
            (t["ad_limits"], "limit_id"),
            (t["ab_tests"], "comparison_id"),
            (t["ab_tests"], "arm_id"),
        ):
            self.source_ids.update(r[key] for r in rows)


def _group(rows: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        out[r[key]].append(r)
    return out


@lru_cache(maxsize=1)
def load_dataset() -> Dataset:
    return Dataset()
