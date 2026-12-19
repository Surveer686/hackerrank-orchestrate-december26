# Decision rules inferred from the worked samples

Living notes. Each rule cites the sample case that shows it; later phases implement
and test these against `code/evaluation/compare_samples.py`.

## Data linkage
- `case_scopes.case_id` ties scopes to a request; scopes with `case_id IS NULL` are peer scopes.
- `delivery_report.scope_id` → scope, `delivery_report.ad_id` → `ads.ad_id`.
- `outcome_reports` / `secondary_reports` / `video_segment_metrics` hang off `delivery_id`.
- `ad_limits` is keyed by (`scope_id`, `ad_id`) and is dated by `effective_on` / `reported_on`.

## Cutoff (`as_of`)
- Only records with `reported_on <= as_of` are visible (case_01: `secondary-report_05`, reported
  2026-06-08, is ignored; the 2026-06-05 row with `settles_on` 2026-06-08 makes the metric `pending`).
- A visible row with `count`/`numerator` NULL and a `settles_on` date means **pending**:
  value `null`, `meets_limit: null`, and the ad is not funded on that evidence (case_01 Seattle text,
  case_02 ad_02/ad_04).

## Metrics
- `cost_per_outcome` = delivery `spend_usd` ÷ outcome-stage `count`, rounded to 2 dp
  (case_02 ad_01 Chicago: 62 / 13 = 4.77).
- Secondary rate = numerator ÷ denominator × 100, rounded to 2 dp (1/14 = 7.14).
- `meets_limit` applies the request operator and limit to the rate.
- Decision-metric rows also carry `spend_usd` and `qualifying_outcomes`.
- Units: `USD` for cost and net value, `count` for `max_confirmed_outcomes`, `percent` for secondary.

## Metrics (Phase 2, implemented in `agent/metrics.py`; 270/270 sample rows match)
- One row per (ad, scope). Several deliveries of one ad in one scope are pooled by summing spend,
  outcome counts and secondary numerators/denominators (case_107 ad_156: 582.48 / 168 = 3.47).
- `net_value` = outcomes × (value − incentive per outcome) − spend (case_12: 19 × 26 − 58 = 436).
  When `outcome_value_usd` is blank the value is in the question, per ad (Phase 5 parser).
- Zero confirmed outcomes under `cost_per_outcome` → `unavailable`, `qualifying_outcomes` 0 (case_55).
- Outcome rows whose `measurement_definition` says operational, dashboard or provisional are context,
  not the qualifying count; the latest signed/final snapshot at the cutoff is used (case_164: 23, not 27).
- `partial_window` and `projected` arise only from question instructions (block quotes: quote ÷
  historical spend × outcomes, rounded down).

## Eligibility
- Scopes with `eligible = 0` are never funded, even when their numbers look best
  (case_02: the "30 Chicago kit requests" came from ineligible `scope_35`).
- Ineligible scopes are left out of `decision_metrics_json` (case_02 lists only scopes 40 and 54).

## Allocation
- In each eligible scope, fund the best primary metric among ads that pass the secondary limit
  with a confirmed value.
- Amount = min(scope `max_spend_usd`, applicable `ad_limits.max_spend_usd`, remaining budget)
  (case_01 Boston text: scope 70, ad limit 55 → 55).
- Budget that no supported placement can absorb stays unallocated (case_01: 15; case_13: all 200).
- Some samples split one scope across two ads (case_16, case_26): when an ad-level limit caps the
  best ad below the scope cap, the next passing ad takes the remaining room. To confirm in Phase 3.

## Output form
- Allocations and unallocated amounts are whole dollars in the samples; metric values have 2 dp.
- Evidence refs cite the request itself (`case_xx`), scopes, outcome/secondary reports, limits,
  deliveries, A/B tests and video segments by their IDs.

## Ad limits (Phase 1, implemented in `agent/tools.py`)
- A limit applies when `reported_on <= as_of` and `effective_on <= as_of`; the latest applicable
  limit supersedes earlier ones (case_100: provisional $75 → signed $95; next window $160 effective
  after the cutoff is not used today).
- A `$0` limit is a hard stop for that ad in that scope (case_17, case_35).
- The scope cap is shared by all ads in the scope; an ad limit caps only that ad (case_16: ad_69 $30,
  ad_70 fills the other $45 of London's $75).
- Allocation is greedy across all scopes by primary metric, not scope by scope (case_17: the second
  city gets only the $59 left of the budget).
- Some limit reasons carry terms (signed contribution per order, indivisible booking); these need the
  Phase 5 parser.

## Allocation (Phase 3, implemented in `agent/allocate.py`; 37/37 sample allocations match)
- `net_value` and `max_confirmed_outcomes` rank by value or outcomes per historical dollar
  (case_12: ad_53 in scope_101 at 329/61 beats scope_46 at 343/73).
- An eligible scope with an empty `max_spend_usd` has no scope cap; ad limits and budget still apply.
- Every in-force limit has a dollar `max_spend_usd`; `remaining_capacity` is only ever 0 alongside a $0 limit.
- "Next-cycle" / "Next release" limits are never in force at the cutoff (effective later).
- Block mode (question says "Book at most one complete block" or "full-budget alternatives"): each
  in-force limit price is an all-or-nothing block; projected outcomes = floor(price ÷ historical spend ×
  historical outcomes); pick the single best; for net value use the signed contribution in the limit
  reason minus the per-order incentive, minus the price, and book only if positive (case_59: 46.65).
- "Require at least N confirmed outcomes" removes candidates below N.
- Per-ad contribution values can be in the question ("$22 per qualifying unit for ad_09"), used when
  their stated effective date is on or before `as_of`.

## Comparisons (Phase 4, implemented in `agent/compare.py`; 37/37 sample signatures match)
- Analyze every comparison whose arm rows are all reported by `as_of`; use recorded comparison/arm IDs.
- Pool an arm's deliveries when they are batches of one roster ("Second treatment delivery ... disjoint
  subjects"). "Refill delivery under the treatment label. Scope recorded separately" is reported but
  excluded; refills always sit in an ineligible scope with overlap or contamination notes.
- Credit a specific element only when exactly one concrete change is recorded. "Changed in both X and Y",
  a CTA change on top of a copy change, a different edition, or "changed the presentation" → whole-ad result.
- Propose a test when the question asks to propose/draft/sketch/specify a test or follow-up, or what
  would justify switching (case_01, 30, 32, 33, 34, 636, 637).
- Test cost = 2 × per-arm minimum + one-time setup fee; available = budget left after the rollout;
  `unallocated_budget_usd` never subtracts the test.

## Open questions (Phase 5)
- Requests with tiny or zero budgets (case_32–35, case_636/637) that focus on test proposals.
- Creative slot requirements in limit reasons ("Signed trafficking handoff ...") need creative inspection.
