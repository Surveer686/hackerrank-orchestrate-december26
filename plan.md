# Build plan: Campaign allocation agent

Goal: one evidence-backed plan per request in `dataset/marketing_requests.csv` (500 rows),
written to `output.csv`, plus an evaluator, usage report and submission archives.

Approach: the numbers come from plain code (retrieval, cutoff filtering, metrics, caps, budget),
which keeps them exact and repeatable. Claude (`claude-opus-5-5`, configurable) handles language:
reading each question, describing the creatives, writing recommendations and rationale.

Progress check after every phase: `python code/main.py --set sample` then
`python code/evaluation/compare_samples.py -v`.

| Metric (sample harness) | Phase 0 baseline | Target |
| --- | --- | --- |
| alloc_exact | 0.054 | ≥ 0.90 |
| unalloc_ok | 0.054 | ≥ 0.90 |
| metric_acc | 0.000 | ≥ 0.95 |
| cmp_ok | 0.811 | 1.00 |
| evid_recall | 0.055 | ≥ 0.80 |

---

## Phase 0: Setup and sample harness ✅
- [x] Read problem statement, README, SUBMISSION, JSON field guide, dataset schemas
- [x] Profile requests (objectives, secondary operators, question keywords)
- [x] `.gitignore` for log, output, zips, `.env`, caches
- [x] `code/requirements.txt`, `code/config.example.env`, `code/README.md` skeleton
- [x] `code/main.py` CLI (`--set scored|sample`, `--case`, `--limit`)
- [x] `code/agent/io.py` contract-compliant CSV writer (UTF-8, LF, compact JSON)
- [x] `code/evaluation/validate_output.py` contract checks
- [x] `code/evaluation/compare_samples.py` sample regression harness
- [x] `code/docs/rules.md` first inferred rules (case_01, case_02)
- [ ] Install SDK locally: `pip install -r code/requirements.txt`
- [ ] Credentials available: `ant auth login` or `ANTHROPIC_API_KEY` (needed by Phase 5)

## Phase 1: Data layer and tools (no LLM) ✅
- [x] `agent/data.py`: open the SQLite DBs read-only, load once, index by key
- [x] Brief loader: parse `campaign_briefs/*.md` (budget, testing allowance, qualifying outcome)
- [x] Tool functions in `agent/tools.py` returning records with their source IDs:
  - [x] `get_brief`, `get_scopes(case_id)`, `get_ads(campaign_id)` (client vs peer)
  - [x] `get_deliveries(scope_ids)`, `get_peer_deliveries(peer_ad_ids)`
  - [x] `get_outcomes(delivery_id)`, `get_secondary(delivery_id, metric)`
  - [x] `get_ad_limits(scope_id)`, `get_ab_tests(delivery_ids)`, `get_video_segments(delivery_id)`
  - [x] `retrieve_case(request)` bundles everything and logs each tool call for traces
- [x] Cutoff rules: `reported_on <= as_of`; latest snapshot per delivery/event or metric
- [x] Pending detection: NULL count with `settles_on`; zero denominator → unavailable
- [x] Ad-limit resolution: latest visible limit with `effective_on <= as_of`; future windows kept separately
- [x] Unit tests (`code/tests/test_tools.py`, 12 passing) incl. every request retrieves brief, scopes, deliveries
- Moved to Phase 2: 42 scored deliveries have no row for the request's `success_event`, and 155 outcome
  rows carry a `measurement_definition` that must be checked against the qualifying outcome

## Phase 2: Metric engine ✅
- [x] Deliveries with no row for `success_event` → `unavailable`
- [x] Operational / dashboard / provisional exports never replace a signed count (case_164, case_323)
- [x] `cost_per_outcome` = spend ÷ confirmed outcomes (2 dp); zero outcomes → `unavailable`
- [x] `net_value` = outcomes × (value − incentive per outcome) − spend; per-ad value map supported
- [x] `max_confirmed_outcomes` = confirmed count
- [x] Secondary rate = numerator ÷ denominator × 100; operators `<=`, `<`, `>=`, `>` → `meets_limit`
- [x] Statuses `confirmed`, `pending`, `unavailable`; `project_outcomes` helper for block quotes
- [x] Pool deliveries per (ad, scope): sums spend, counts, numerators and denominators (case_107, case_58)
- [x] Decision-metric rows with `spend_usd` and `qualifying_outcomes`; internal `_` keys for traces
- [x] Harness: metric_acc 1.000 on samples (270/270 rows); 25 unit tests pass
- Moved to Phase 5: per-ad unit values from the question text (32 scored `net_value` rows are
  `unavailable` without them), `projected` block counts and `partial_window`, which only arise
  from question instructions

## Phase 3: Allocation optimizer ✅
- [x] Candidates: eligible client scope × campaign ad with confirmed primary and passing secondary
- [x] Rank globally: lowest cost; net value and outcomes per historical dollar (case_12)
- [x] Cap = min(scope room, in-force ad limit, budget left); `$0` limit = hard stop; empty scope cap = no
      scope cap (80 eligible scopes)
- [x] Spill-over: the next passing ad fills a scope when an ad limit caps the best one (case_16, case_26)
- [x] Question rules (regex): "at least N confirmed outcomes", per-ad contribution values with an
      effective date, block mode ("one complete block" / "full-budget alternatives")
- [x] Limit terms: indivisible bookings, signed contribution per order (case_59, case_145)
- [x] Block mode: projected outcomes = floor(price ÷ spend × outcomes); book the single best block;
      net value only when positive; `projection` object added to the metric row
- [x] Whole-dollar rounding; `unallocated = budget − Σ allocations` (test costs excluded)
- [x] Per-case decision trace (`code/traces/<case_id>.json`): tool calls, rules, metrics, every
      candidate funded or skipped with the reason
- [x] Harness: alloc_exact 1.000, unalloc_ok 1.000 (37/37); 35 unit tests pass
- [x] Scored run: 0 budget, cap, limit or eligibility violations; 2 of 500 fund nothing (both justified)
- Moved to Phase 5: question instructions the regexes do not cover (creative slot requirements in
  limit reasons, which edit may go live)

## Phase 4: Comparisons and test proposals ✅
- [x] Analyze every A/B test visible at the cutoff (96 in the scored set): per-arm spend, outcomes,
      primary, secondary with counts, limit check, pending arms, which arm leads
- [x] Pool "second treatment" batches on the same roster; keep "refill ... recorded separately"
      deliveries out of the arm (ab-test_219, 596, 52, 541)
- [x] `varied` from the recorded change sentences (treatment caption quoted for added opening lines);
      credit a single element only when exactly one concrete change is recorded
- [x] Language comparisons: report the audience language setting of the tested scope
- [x] Proposed test when the question asks for one (103 scored): base ad, arms, `varied`, `held_fixed`,
      `decision_rule` on primary + secondary limit
- [x] Feasibility when priced: `estimated_cost_usd` (both arms + setup fee), `available_for_test_usd`
      (unallocated after rollout), `fits_budget`, affordable per arm, shortfall (case_636/637)
- [x] `fits_deadline` omitted: no scored request states a result date for the test
- [x] Harness: cmp_ok 1.000 (37/37); 45 unit tests pass
- Moved to Phase 5: the 26 "changed the presentation" tests need the creative inspected to say what
  changed; proposed-test elements and timestamps need the creative index

## Phase 5: LLM work (Gemini default, Claude optional) ✅
- [x] SDK installed (`anthropic` 1.17, `imageio-ffmpeg` for frames); `.env` loader (git-ignored)
- [x] `agent/llm.py`: structured JSON calls (`output_config.format`), explicit effort, refusal check,
      server-side fallback (`fallbacks: "default"`), disk cache keyed by request hash, usage log per run
- [x] `agent/creative.py`: on-demand creative index (images; videos at 1 frame/s with timestamps),
      cached per media file; deterministic segment engagement (CTA clicks per 100 playbacks)
- [x] `agent/writer.py`: one call per case that needs creative judgement (328/500): creative
      recommendations, sharper proposed test, "presentation" test notes, rationale, citations
- [x] Validation: model never sets amounts/metrics/costs; unknown ad or source IDs dropped; rationale
      with numbers absent from the facts rejected (deterministic rationale kept)
- [x] Offline fallback: segment-based recommendation (matches case_01 and case_34 sample citations)
- [x] Tests: 49 pass (no model calls)
- [x] Switched to Gemini (`google-genai`, `gemini-3.8-flash`): Anthropic API unavailable to the user;
      provider switch `CAMPAIGN_AGENT_PROVIDER`; videos sent whole to Gemini
- [x] Credentials: `GEMINI_API_KEY` in git-ignored `.env`; smoke test on case_34
- [x] Free tier: gemini-3.8-flash capped at 20 requests/day, so default is gemini-3.5-flash-lite with
      failover to gemini-3.1-flash-lite, pacing at 10 requests/minute
- [x] Sample trial and full scored run on the free tier: 375 calls, 0 API errors, $0
- [x] Timestamp check against real video length (37 times fixed)
- Question parsing stays deterministic (regex rules in `allocate.py`); the model does not set numbers

## Phase 6: Assembly and validation ✅
- [x] `pipeline.plan_case` wires phases 1–5 into the output columns
- [x] Evidence refs: request, scopes, reports, limits, deliveries, tests, segments, creatives
- [x] Every cited `source_id` exists in the dataset
- [x] Per-case error isolation for model calls (failure falls back and is logged in the trace)
- [x] Validator passes: header, 500 unique case IDs, JSON arrays of objects, LF, budget reconciles

## Phase 7: Evaluator (`code/evaluation/main.py`) ✅
- [x] Evidence checks: correct case scopes, no post-cutoff records, cited IDs exist
- [x] Reasoning checks: recompute funded metrics from raw records; completed tests visible with recorded arms;
      test cost arithmetic; creative claims (client ads, real sources, video times)
- [x] Decision checks: eligibility, scope and ad caps, secondary limit, budget arithmetic, unallocated money explained
- [ ] (skipped) LLM judge: checks are deterministic; rationale numbers traced to records instead
- [x] Calibrate on the 37 samples
- [x] Write `code/evaluation/evaluation.md`: one verdict per scored `case_id` with reason and relevant steps
- [x] 14 checks (E1-E4, R1-R5, D1-D5), independent recomputation from raw tables; coverage counts in the report
- [x] Fault-injection tests (code/tests/test_evaluator.py): planted mistakes are caught
- [x] Results: samples 37/37 PASS and 37/37 allocation agreement; scored 500/500 PASS
- [x] Fix the agent for failures, never the CSV (no failures on the final run)

## Phase 8: Full run, reports, packaging
- [ ] Final full run: `python code/main.py` → `./output.csv`
- [ ] Validator and evaluator on the final run
- [ ] `code/evaluation/usage_report.md`: providers, models, calls, input/output tokens, totals,
      averages per request, estimated cost (per model and overall)
- [ ] Scored agent traces included in `code/`
- [ ] README complete: setup, one reproduce command, how comparisons are used, how the evaluator works,
      costs and nondeterminism
- [ ] Stage `submission-stage/` (no `.git`, caches, dataset, `.env`, venvs) → `code.zip`;
      extract to a clean dir and check the run command works
- [ ] Export coding-agent sessions → `agent-trace.zip` (per `agent_trace_instructions.md`)
- [ ] `chat_transcript.zip` with `log.txt` and `agent-trace.zip` at the root
- [ ] Upload manually on the challenge page or via Orchestrate MCP; review before final submission
