"""CSV input/output helpers that follow the published output contract."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Iterable

from .config import OUTPUT_COLUMNS


def read_requests(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def plan_to_row(plan: dict) -> dict:
    """Serialise one plan dict into a CSV row (compact single-line JSON cells)."""
    row = {}
    for col in OUTPUT_COLUMNS:
        value = plan.get(col)
        if col.endswith("_json"):
            row[col] = _compact(value if value is not None else [])
        elif col == "unallocated_budget_usd":
            row[col] = _fmt_number(value)
        else:
            row[col] = "" if value is None else str(value)
    return row


def _fmt_number(value) -> str:
    if value is None:
        return ""
    value = round(float(value), 2)
    return str(int(value)) if value == int(value) else str(value)


def write_output(path: Path, plans: Iterable[dict]) -> None:
    """Write UTF-8, LF line endings, exact header order."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            writer.writerow(plan_to_row(plan))
