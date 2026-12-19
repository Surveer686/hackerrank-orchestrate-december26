"""Entry point: generate one campaign plan per marketing request.

Usage (from the repository root):
    python code/main.py                     # scored run -> ./output.csv
    python code/main.py --set sample        # sample run -> code/runs/sample_output.csv
    python code/main.py --set sample --limit 5
    python code/main.py --workers 12        # parallel cases (model calls are network-bound)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import config, llm  # noqa: E402
from agent.io import read_requests, write_output  # noqa: E402
from agent.data import load_dataset  # noqa: E402
from agent.pipeline import plan_case  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", choices=["scored", "sample"], default="scored")
    parser.add_argument("--requests", type=Path, help="Override the requests CSV path")
    parser.add_argument("--out", type=Path, help="Override the output CSV path")
    parser.add_argument("--limit", type=int, help="Only plan the first N requests")
    parser.add_argument("--case", action="append", help="Only plan these case_ids (repeatable)")
    parser.add_argument("--workers", type=int, default=config.WORKERS, help="Cases planned in parallel")
    args = parser.parse_args(argv)

    if args.set == "sample":
        requests_path = args.requests or config.SAMPLE_REQUESTS_CSV
        out_path = args.out or config.RUNS_DIR / "sample_output.csv"
    else:
        requests_path = args.requests or config.REQUESTS_CSV
        out_path = args.out or config.OUTPUT_CSV

    requests = read_requests(requests_path)
    if args.case:
        wanted = set(args.case)
        requests = [r for r in requests if r["case_id"] in wanted]
    if args.limit:
        requests = requests[: args.limit]

    model_on = llm.available()
    if model_on:
        print(f"Model: {config.PROVIDER} {config.model_name()} (run {llm.RUN_ID})")
    else:
        print(f"Model calls off ({llm.disabled_reason()}); deterministic fallbacks only")
    load_dataset()  # load once before threads start
    start, done = time.time(), [0]

    def run(r):
        plan = plan_case(r)
        done[0] += 1
        if done[0] % 25 == 0 or done[0] == len(requests):
            print(f"  {done[0]}/{len(requests)} cases ({time.time() - start:.0f}s)", flush=True)
        return plan

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        plans = list(pool.map(run, requests))  # keeps input order
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_output(out_path, plans)
    marker = config.RUNS_DIR / f"last_run_{args.set}.json"
    marker.write_text(json.dumps({"run_id": llm.RUN_ID, "output": str(out_path), "cases": len(plans),
                                  "provider": config.PROVIDER, "models": config.model_names(),
                                  "model_calls_enabled": model_on,
                                  "finished": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=1), encoding="utf-8")
    print(f"Wrote {len(plans)} plans to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
