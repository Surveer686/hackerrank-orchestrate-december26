# Campaign allocation agent

Recommends which ads to fund, where, and how much for each marketing request, using only evidence
available at the request's `as_of` cutoff. Every number in a plan (allocations, metrics, test costs) is
computed by code; a model (Google Gemini) inspects the creatives and writes the creative
recommendations, test designs and rationale, and code validates what it writes before it reaches the CSV.

## Setup

Requires Python 3.10+. Put the `code/` folder next to the kickoff `dataset/` folder (the repository
root of the challenge checkout), then from that root:

```bash
python -m pip install -r code/requirements.txt
```

Model access (optional): copy `code/config.example.env` to `.env` at the repository root and set
`GEMINI_API_KEY` (create one at https://aistudio.google.com/apikey; the free tier is enough). Never commit
`.env`. Without a key the run still completes: all numbers are identical, and creative recommendations and
rationale fall back to deterministic templates built from the segment metrics and ad copy.

## Reproduce `output.csv`

One command, from the repository root:

```bash
python code/main.py
```

It plans all 500 requests in `dataset/marketing_requests.csv` and writes `./output.csv`, one trace per case
to `code/traces/`, and the run's model usage to `code/runs/usage.jsonl`. With the free tier it takes about
40 minutes (model calls are paced at 10 per minute); with a warm cache it takes seconds.

Checks and reports:

```bash
python code/evaluation/validate_output.py         # output contract: header, case IDs, JSON cells, budget
python code/evaluation/main.py                    # evaluator -> code/evaluation/evaluation.md
python code/evaluation/usage_report.py            # tokens and cost of the run -> code/evaluation/usage_report.md
python code/main.py --set sample                  # the 37 sample requests -> code/runs/sample_output.csv
python code/evaluation/compare_samples.py -v      # sample run vs the worked sample plans
python code/evaluation/main.py --set sample       # evaluator on the samples, with agreement vs worked plans
python -m unittest discover -s code/tests         # 58 unit tests (never call the model)
```

## How it works

1. **Retrieve** (`agent/tools.py`): the client brief, the case's scopes, the client's ads and peer ads,
   deliveries, outcome and secondary reports, ad limits, A/B tests and video segment metrics. Every report
   is filtered to `reported_on <= as_of`; the latest snapshot wins; operational, dashboard or provisional
   counts never count as qualifying outcomes; a visible NULL count with a settle date is *pending*.
2. **Measure** (`agent/metrics.py`): per (ad, scope), spend, qualifying outcomes, the client's primary
   metric (cost per outcome, net value or confirmed outcomes) and the secondary rate with its limit check.
3. **Allocate** (`agent/allocate.py`): only eligible scopes and the client's own ads with confirmed
   evidence that meets the secondary limit can be funded. Candidates are ranked by the objective and filled
   greedily up to the scope cap, the in-force ad limit and the budget; request rules (minimum outcomes,
   one indivisible block, positive net value, per-ad contribution values) come from the question. Money with
   no supported use stays unallocated, with a reason per placement.
4. **Compare** (`agent/compare.py`): see below.
5. **Write** (`agent/creative.py`, `agent/writer.py`, `agent/llm.py`): for the 328 cases that need creative
   judgement, Gemini gets only the computed facts plus descriptions of the creatives (images, or whole
   videos with timestamps). Code then drops recommendations for non-client ads and unknown source IDs,
   checks every video time against the real video length (fixing seconds written as minutes, removing
   impossible times), and rejects a rationale that contains a number not found in the facts.
6. **Trace** (`code/traces/<case_id>.json`): tool calls, question rules, every metric row, each allocation
   decision and its reason, comparisons, and what the writer changed or rejected.

### How comparison results are used

Every A/B test visible at the cutoff is analyzed arm by arm (spend, outcomes, primary metric, secondary
rate with counts and the limit check). Second-treatment batches of the same arm are pooled; refills
recorded separately are excluded. A single element (caption, CTA, image) gets the credit only when it is
the one recorded change; otherwise the result is reported as a comparison of the whole ads, and the
writer describes what actually differs between the creatives. Today's allocation is decided from the
per-placement evidence; the test findings explain and support it in `comparisons_json`. When the question
asks for a test, the agent proposes two arms that differ in one element, lists what stays fixed, gives a
decision rule that switches only if the primary metric improves and the secondary metric stays within its
limit once both arms settle, and, when the request prices the test, checks 2 × per-arm minimum + setup fee
against the budget left after the rollout (`fits_budget`, `shortfall_usd`).

### How the evaluator reviews decisions

`code/evaluation/main.py` re-reads the raw tables and recomputes what it checks without using the
agent's metric, allocation or comparison code. For each case it checks:

- **Evidence**: cited IDs exist; nothing cited was reported after `as_of`; the brief was retrieved and is
  cited; funded scopes and their outcome and secondary reports are cited.
- **Reasoning**: funded spend, outcomes, cost per outcome and secondary rate match an independent
  recomputation; completed tests were visible at the cutoff and name recorded arms; proposed-test cost is
  2 × per-arm + fee and `fits_budget` matches the money left; creative recommendations target client ads,
  cite real sources and use times inside the video; rationale numbers trace to records.
- **Decision**: allocations plus unallocated equal the budget; funded ads and scopes are eligible; spend
  stays within scope caps and in-force ad limits; every funded placement meets the secondary limit on
  confirmed evidence; money left unallocated is explained.

Verdicts are PASS, PASS WITH NOTES (advisory checks only) or FAIL, with the reason and per-step marks for
every case in `evaluation/evaluation.md`. Unit tests plant mistakes (over budget, wrong scope, future
citation, wrong metric, test-cost mismatch, bad video time) and confirm the evaluator fails each one.
On the submitted run: 500/500 PASS; on the samples, 37/37 PASS and 37/37 allocations equal to the worked plans.

### Model costs and reproducibility

- Model: Gemini API, `gemini-3.5-flash-lite` (failover to `gemini-3.1-flash-lite` when a model's daily
  free quota runs out). The submitted run used 397 model calls and about 1.26M tokens, $0 actually billed
  (free tier), about $1.22 at paid list prices. Details in `evaluation/usage_report.md`.
- Allocations, unallocated amounts, metrics and test costs are deterministic and do not depend on the
  model: they are identical with or without a key.
- Model replies are cached by a hash of the request in `code/.cache/` (not included in the zip). A rerun
  with the cache reproduces `output.csv` byte for byte; a fresh run calls the model again, and the wording
  of creative recommendations and rationale can differ (and the free tier's daily limits may require
  continuing the next day; cached replies are kept, so the run resumes where it stopped).
- Claude can be used instead with `CAMPAIGN_AGENT_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`.

## Layout

| Path | Purpose |
| --- | --- |
| `main.py` | Entry point (`--set scored|sample`, `--workers`, `--case`, `--limit`) |
| `agent/config.py` | Paths, model and runtime settings; reads `.env` |
| `agent/data.py` | Read-only, in-memory load of the SQLite tables and campaign briefs |
| `agent/tools.py` | Retrieval tools with the `as_of` cutoff applied; logs each call for traces |
| `agent/metrics.py` | Primary and secondary metrics per (ad, scope), statuses and limit checks |
| `agent/allocate.py` | Question rules, limit terms, greedy and single-block allocation with reasons |
| `agent/compare.py` | Completed A/B analysis (pooling, credit rules) and proposed tests with feasibility |
| `agent/creative.py` | Creative descriptions (images, whole videos), segment engagement, timestamp checks |
| `agent/writer.py` | Prompt and schema for the per-case model call; validation of its output |
| `agent/llm.py` | Model client (Gemini default, Anthropic optional): structured JSON, cache, pacing, usage log |
| `agent/pipeline.py` | Per-request planning pipeline and trace writer |
| `agent/io.py` | CSV reading and contract-compliant writing (UTF-8, LF, compact JSON) |
| `traces/` | One decision trace per scored case |
| `evaluation/main.py` | Evaluator; `evaluation/evaluation.md` is its report on the submitted run |
| `evaluation/usage_report.py` | Usage report; `evaluation/usage_report.md` covers the submitted run |
| `evaluation/validate_output.py` | Output contract checks |
| `evaluation/compare_samples.py` | Sample regression harness |
| `tests/` | Unit tests |
| `docs/rules.md` | Decision rules inferred from the worked samples |
| `config.example.env` | Runtime settings template (no secrets) |
| `requirements.txt` | Dependencies |

Prompts live in code: `agent/writer.py` (`SYSTEM`, `SCHEMA`) and `agent/creative.py` (`DESCRIBE_SYSTEM`,
`DESCRIBE_SCHEMA`).
