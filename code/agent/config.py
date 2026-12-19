"""Paths and runtime settings. Everything is overridable through environment variables."""
from __future__ import annotations

import os
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent


def _load_dotenv() -> None:
    """Read KEY=VALUE lines from a git-ignored .env (repo root or code/) without overriding the shell."""
    for path in (REPO_ROOT / ".env", CODE_DIR / ".env"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()
DATASET_DIR = Path(os.environ.get("CAMPAIGN_DATASET_DIR", REPO_ROOT / "dataset"))

REQUESTS_CSV = DATASET_DIR / "marketing_requests.csv"
SAMPLE_REQUESTS_CSV = DATASET_DIR / "sample_marketing_requests.csv"
SAMPLE_OUTPUT_CSV = DATASET_DIR / "sample_output.csv"
OUTPUT_CSV = REPO_ROOT / "output.csv"

CACHE_DIR = CODE_DIR / ".cache"
RUNS_DIR = CODE_DIR / "runs"
TRACES_DIR = CODE_DIR / "traces"

PROVIDER = os.environ.get("CAMPAIGN_AGENT_PROVIDER", "gemini").lower()
# Comma-separated; later models are used when an earlier one's daily free quota runs out.
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODEL", "gemini-3.5-flash-lite,gemini-3.1-flash-lite").split(",") if m.strip()]
RPM = float(os.environ.get("CAMPAIGN_AGENT_RPM", "10"))  # request starts per minute; 0 = unpaced
MODEL = os.environ.get("CAMPAIGN_AGENT_MODEL", "claude-opus-5-5")  # used when PROVIDER=anthropic
EFFORT = os.environ.get("CAMPAIGN_AGENT_EFFORT", "medium")
WORKERS = int(os.environ.get("CAMPAIGN_AGENT_WORKERS", "8"))


def model_names() -> list[str]:
    return GEMINI_MODELS if PROVIDER == "gemini" else [MODEL]


def model_name() -> str:
    return model_names()[0]
OFFLINE = os.environ.get("CAMPAIGN_AGENT_OFFLINE", "0") == "1"
LLM_CACHE_DIR = CACHE_DIR / "llm"
CREATIVE_INDEX_DIR = CACHE_DIR / "creatives"
USAGE_LOG = RUNS_DIR / "usage.jsonl"

# USD per million tokens (paid-tier list prices, checked 2026-12-13) for the usage report.
# Gemini Flash prices double from 2027-01-01 ($1.50 input / $7.50 output).
PRICES = {
    "gemini-3.8-flash": {"input": 0.75, "output": 3.75, "cache_write": 0.75, "cache_read": 0.075},
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75, "cache_write": 0.75, "cache_read": 0.075},
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50, "cache_write": 0.30, "cache_read": 0.03},
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50, "cache_write": 0.25, "cache_read": 0.025},
    "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00, "cache_write": 2.00, "cache_read": 0.20},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_write": 5.00, "cache_read": 0.20},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00, "cache_write": 6.25, "cache_read": 0.50},
}

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]
