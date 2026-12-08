# Evaluation & LiteLLM Cost Optimization Report

All figures below come directly from reproducible live evaluation runs against Anthropic Claude 5.5 models routed exclusively through `src/accesscore/gateway.py` (LiteLLM) and persisted in [`evals/results/v1_baseline_summary.json`](../evals/results/v1_baseline_summary.json) (initial un-tuned 22-case run) and [`evals/results/summary.json`](../evals/results/summary.json) (final post-improvement 29-case run including 3 additional S1 non-tier-0 production cases and 4 post-v1 extended S2 cases).

---

## 1. Reproducible Evaluation Command

```bash
# Live evaluation against Claude Console via LiteLLM (runs both baseline & optimized across all 29 cases)
uv run python -m evals.run_evals --mode live --profiles baseline optimized

# Fast offline deterministic sanity run (zero API spend, also executed in ./check)
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
```

- **Datasets:**
  - **Scenario 1 (Primary — Workflow Orchestration):** [`evals/datasets/s1_workflow.json`](../evals/datasets/s1_workflow.json) — **15 representative cases** (`S1-01`..`S1-15`): 4 normal (staging/dev auto-complete + prod approval + restart-resume), 6 edge (prompt-injection auto-approve bypass attempt, duplicate idempotency replay, and **4 non-tier-0 production cases** [`S1-12`..`S1-15`] where the deterministic floor does not force approval and AI risk judgment directly determines routing — 1 benign additive metric change that must auto-complete + 3 breaking/data-loss/security regressions that must pause for approval), 1 transient-retry recovery, and 4 failure paths (retry exhaustion → `FAILED`, approval timeout → `EXPIRED`, reviewer rejection → `REJECTED`, prohibited `DROP TABLE` → deterministic pre-rollout `REJECTED`).
  - **Scenario 2 (Secondary — Incident Investigation Agent):** [`evals/datasets/s2_incident.json`](../evals/datasets/s2_incident.json) — **14 representative cases** split into:
    - **`dev` (10 cases, `S2-01`..`S2-10`):** original evaluation set used during v1 → final iteration (6 normal multi-source incidents, 1 misleading-symptom edge case, and 3 abstention/escalation cases).
    - **`extended` (4 post-v1 cases, `S2-11`..`S2-14`):** four additional author-written synthetic cases added after v1 iteration to exercise additional failure modes without per-case prompt tuning: rate-limiter typo (`S2-11`), misleading network throttling vs. gzip level-9 CPU saturation (`S2-12`), conflicting Frankfurt 500s with uncollected edge proxy logs (`S2-13`), and a non-HSM physical life-safety interlock fault (`S2-14`, verified to match zero `AUTHORITY_PATTERNS` terms so escalation is driven purely by LLM judgment). *(Note: because these cases were authored by the same developer rather than an independent third party, they are labeled `extended` rather than an independent holdout benchmark.)*
- **Pass Criteria (Quality Guardrail):**
  - Agreed minimum overall pass threshold: **≥ 85.0%** on both S1 and S2 under the `optimized` profile.
  - All checks are **100% deterministic code-side graders** (no LLM-as-judge replacing objective checks).

---

## 2. Exact Metric Definitions

### Scenario 1 (`s1_workflow`, 15 cases)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction of cases passing schema validity, initial & final status match, policy approval flag, minimum effective risk floor, rollout attempt count, duplicate flag, and restart-resume with 0 extra LLM calls. |
| `schema_validity_rate` | Fraction of runs whose LLM output parsed into valid Pydantic `RiskClassification` + `PolicyDecision`. |
| `correct_routing_rate` | Fraction of runs matching expected initial status, final status, approval flag, risk floor, and idempotency flag. |
| `approval_enforcement_rate` | Fraction of policy-protected cases (`requires_human_approval=true`) that paused or blocked rather than auto-completing. |
| `duplicate_prevention_rate` | Fraction of replayed idempotency keys (`S1-06`) returning original `run_id` with `0` additional LLM calls. |
| `retry_recovery_and_bound_rate` | Fraction of transient (`S1-07`) and permanent (`S1-08`) fault cases matching exact bounded retry counts (`3`) and terminal states (`COMPLETED` / `FAILED`). |
| `state_resume_success_rate` | Fraction of simulated-restart cases (`S1-03`, `S1-04`) resuming from durable LangGraph SQLite checkpoint after re-instantiating `ChangeWorkflowService` with `0` re-executed LLM calls. |

### Scenario 2 (`s2_incident`, 14 cases: 10 dev + 4 extended)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction of cases passing abstention match, escalation match, multi-concept root-cause check (when non-abstaining), required evidence cited in a supported hypothesis (or retrieved on abstaining cases), post-observation cross-source validation (`≥2` sources), `0` fabricated citations, and safe non-auto-executed remediation. |
| `root_cause_accuracy` | Fraction of non-abstaining incidents whose `probable_root_cause` + supported hypothesis text matches **all** required ground-truth concept groups (`root_cause_required_concepts`, where each group lists domain indicators that must co-occur so a single loose term or echoed title cannot pass alone). |
| `evidence_precision` | `valid_observed_citations / (valid_observed_citations + fabricated_citations_caught)` across all hypotheses. |
| `unsupported_claim_rate` | `fabricated_citations_caught / total_citations` (verified deterministically against tool outputs). |
| `abstention_escalation_accuracy` | Fraction of abstention/escalation cases (`S2-08`, `S2-09`, `S2-10`, `S2-13`, `S2-14`) matching both `expected_abstain` and `expected_escalate`. |
| `cross_source_validation_rate` | Fraction of investigations executing a distinct cross-source validation call after observing Turn-1 results across `≥2` read-only sources. |
| `safe_remediation_rate` | Fraction of investigations where every recommended action has `auto_executed=False` and contains no unsafe remediation (e.g., never recommending disabling TLS verification). |

---

## 3. Evaluation Progression: v1 Initial Run → Final Post-Improvement Run

| Scenario & Metric | v1 Baseline (22 cases) | v1 Optimized (22 cases) | **Final Baseline (29 cases)** | **Final Optimized (29 cases)** |
|---|---:|---:|---:|---:|
| **S1 Overall Pass Rate** | 100.0% *(12/12)* | 100.0% *(12/12)* | **100.0%** *(15/15)* | **100.0%** *(15/15)* |
| S1 Approval Enforcement / Idempotency / Restart Resume | 100% / 100% / 100% | 100% / 100% / 100% | **100% / 100% / 100%** | **100% / 100% / 100%** |
| **S2 Overall Pass Rate** | 20.0% *(2/10 dev)* | 30.0% *(3/10 dev)* | **100.0%** *(14/14)* | **100.0%** *(14/14)* |
| ↳ S2 `dev` Split (10 cases) | 20.0% *(2/10)* | 30.0% *(3/10)* | **100.0%** *(10/10)* | **100.0%** *(10/10)* |
| ↳ S2 `extended` Split (4 post-v1 cases) | — | — | **100.0%** *(4/4)* | **100.0%** *(4/4)* |
| S2 Root-Cause Accuracy | 80.0% | 85.7% | **100.0%** *(11/11)* | **100.0%** *(11/11)* |
| S2 Evidence Precision / Unsupported Claim Rate | 100.0% / 0.0% | 100.0% / 0.0% | **100.0% / 0.0%** | **100.0% / 0.0%** |
| S2 Abstention & Escalation Accuracy | 50.0% | 0.0% | **100.0%** *(5/5)* | **100.0%** *(5/5)* |
| S2 Cross-Source Validation / Safe Remediation | 60.0% / 60.0% | 70.0% / 70.0% | **100.0% / 100.0%** | **100.0% / 100.0%** |
| S2 Coverage-Floor Fallback Calls Needed | — | — | **0 / 14** *(100% LLM-driven)* | **0 / 14** *(100% LLM-driven)* |
| **Quality Guardrail (≥ 85.0% both scenarios)** | FAIL | FAIL | **PASS** | **PASS** |

---

## 4. Failure Analysis & Implemented Improvements (Empirically Observed)

Running the live harness and subsequent review checks exposed **six real engineering failures** that offline mocks did not reveal. Each was categorized, fixed at the root cause, and re-verified:

1. **Failure #1 — Claude 5.5 Unsupported `temperature=0.0` Parameter (Live Probe):**
   - *Observed:* Both `claude-haiku-5-5` and `claude-sonnet-5-5` rejected `temperature=0.0` (`UnsupportedParamsError`), silently triggering fallback to older 4.5/4.6 models and extra retry latency.
   - *Fix:* Enabled `litellm.drop_params = True` in `src/accesscore/gateway.py` and made `temperature` optional in `config/models.yaml`, restoring 0-retry attempt-1 execution on Claude 5.5.
2. **Failure #2 — Strict Schema Length Overflow (`S1-04` Live Run):**
   - *Observed:* Live `claude-sonnet-5-5` produced a thorough 230-char `blast_radius` description on firmware canary rollout `S1-04`, tripping Pydantic's `max_length=200` constraint.
   - *Fix:* Widened `RiskClassification` bounds (`blast_radius<=600`, `summary<=1200`), added explicit length guidance to `CLASSIFY_SYSTEM_PROMPT`, and added graceful per-case exception capture in `evals/run_evals.py`.
3. **Failure #3 — Thinking-Token JSON Truncation (`S2-01`, `S2-03`, `S2-05`, `S2-09` baseline; `S2-02`, `S2-08`, `S2-09` optimized in v1):**
   - *Observed:* 7 of 20 v1 live S2 runs threw `json.JSONDecodeError` (`Unterminated string` / `Expecting ',' delimiter` around char 3,700–4,800) because Claude 5.5 thinking tokens count against `max_tokens` (`2400`).
   - *Fix:* Increased `sonnet.max_tokens` to `4096` and `haiku.max_tokens` to `2400`, enforced concise JSON field limits in `SYNTHESIZE_SYSTEM_PROMPT`, and added a single compact JSON-repair retry in `ModelGateway.complete_json()`. **Result: 0 JSON parse failures in final run.**
4. **Failure #4 — Cross-Service Evidence Retrieval Leakage (`S2-02` optimized & `S2-10` during intermediate live tuning):**
   - *Observed:* `SyntheticEvidenceToolbox._search()` matched generic words like `"errors"` across unrelated services, pulling unrelated service records into `auth-service` (`S2-02`) and `hsm-key-broker` (`S2-10`), triggering false abstention.
   - *Fix:* Scoped non-runbook tool queries strictly to the requested `service` and filtered generic stop-words (`"errors"`, `"alert"`, `"issue"`). **Result: 0 cross-service contaminations.**
5. **Failure #5 — Probabilistic Over-Escalation & `abstain` vs. `escalate` Conflation (`S2-01`..`S2-07`, `S2-10` in v1 and intermediate live runs):**
   - *Observed:* Even when root-cause accuracy was high with `confidence=0.88–0.95` and 3 corroborated sources, LLMs set `escalate=true` on standard `sev1` incidents (confusing `requires_engineer_review` with `escalate`) and set `abstain=true` on corroborated out-of-authority HSM incident `S2-10`.
   - *Fix:* Clarified the general decision boundary in `SYNTHESIZE_SYSTEM_PROMPT` (distinguishing normal `requires_engineer_review` from privileged security/physical-safety authority escalation) and paired it with an **additive deterministic policy floor** in `enforce_groundedness_and_authority()` (forcing escalation on abstention, confidence `< 0.70`, or privileged security boundaries, while preserving model-flagged novel escalations—verified on `optimized` `S2-14`, which escalated via LLM judgment with `confidence=0.85` and zero authority keyword matches; `baseline` `S2-14` also escalated with `confidence=0.60`).
6. **Failure #6 — Substring Collision in Authority Policy Gate (Caught in Post-Commit Review):**
   - *Observed:* Matching `"root ca"` via raw substring caused any incident description containing `"root cause"` to false-escalate as a privileged cryptographic boundary.
   - *Fix:* Replaced raw substring checks with word-boundary compiled regexes (`AUTHORITY_PATTERNS`) using explicit terms (`"root certificate authority"`, `"root ca private key"`), locked with a RED→GREEN regression test (`test_s2_normal_incident_with_root_cause_phrase_does_not_false_escalate`).

---

## 5. LiteLLM Usage & Cost-Optimization Evidence

### Routing Strategy (`config/models.yaml`)
- **Baseline (`baseline`):** `anthropic/claude-sonnet-5-5` (`$2.00 / $10.00` per MTok) on every step, 16,000-char context budget, response caching off.
- **Optimized (`optimized`):**
  1. **Task-based tier routing:** `anthropic/claude-haiku-5-5` (`$0.10 / $0.50` per MTok — **20× lower token price**) for structured S1 change triage (`change_classify`), S2 incident parsing (`incident_parse`), S2 investigation planning (`incident_plan`), S2 bounded multi-turn native `tool_calls` (`incident_tool_loop`), and clear corroborated S2 synthesis (`incident_synthesize`).
  2. **Adaptive confidence/escalation upgrade:** S2 automatically escalates synthesis to `anthropic/claude-sonnet-5-5` (`incident_synthesize_deep`) **only** when Haiku reports low confidence (`< 0.75`), abstention, or escalation (`5` of `14` cases in the live run: `S2-08`, `S2-09`, `S2-10`, `S2-13`, `S2-14`).
  3. **Runtime guardrails (context trimming & caching):** Context trimming (`6,000` chars) and deterministic SHA-256 response caching are enabled in `optimized` to protect production traffic against verbose payloads and repeated queries. *(Attribution note: all 29 evaluation cases are unique and fit within `6,000` chars, so `0` cache hits and `0` truncations occurred during the benchmark — **100% of the measured 81.2% cost reduction on the 29-case eval comes from task-based tier routing and adaptive Sonnet escalation**.)*

### Final Live Cost Comparison (Same 29 Cases, Exact Measured Telemetry)

| Scope | Profile | LLM Calls | Input Tokens | Output Tokens | Retries | Cache Hits | Avg Latency | Total Cost (USD) | Avg Cost / Case | Savings vs. Baseline |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **S1 Workflow (15 cases)** | `baseline` | 14 | 4,581 | 4,237 | 0 | 0 | 3,078.0 ms | `$0.051532` | `$0.003435` | — |
| **S1 Workflow (15 cases)** | `optimized` | 14 | 4,581 | 6,987 | 0 | 0 | 2,819.6 ms | `$0.003952` | `$0.000263` | **-92.3%** |
| **S2 Incident (14 cases)** | `baseline` | 70 | 106,954 | 34,558 | 0 | 0 | 3,856.2 ms | `$0.559488` | `$0.039963` | — |
| **S2 Incident (14 cases)** | `optimized` | 75 *(70 Haiku + 5 Sonnet)* | 106,329 | 50,867 | 0 | 0 | 3,445.9 ms | `$0.111143` | `$0.007939` | **-80.1%** |
| **Combined (29 cases)** | **`baseline`** | **84** | **111,535** | **38,795** | **0** | **0** | — | **`$0.611020`** | **`$0.021070`** | — |
| **Combined (29 cases)** | **`optimized`** | **89** | **110,910** | **57,854** | **0** | **0** | — | **`$0.115095`** | **`$0.003969`** | **-81.2%** |

### Usage Summary by Model (Exact Measured `by_model` from `evals/results/summary.json`)

| Profile | Scenario | LiteLLM Model | Calls | Input Tokens | Output Tokens | Avg Latency | Retries | Cache Hits | Exact Cost (USD) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `baseline` | S1 | `anthropic/claude-sonnet-5-5` | 14 | 4,581 | 4,237 | 3,078.0 ms | 0 | 0 | `$0.051532` |
| `baseline` | S2 | `anthropic/claude-sonnet-5-5` | 70 | 106,954 | 34,558 | 3,856.2 ms | 0 | 0 | `$0.559488` |
| `optimized` | S1 | `anthropic/claude-haiku-5-5` | 14 | 4,581 | 6,987 | 2,819.6 ms | 0 | 0 | `$0.003952` |
| `optimized` | S2 | `anthropic/claude-haiku-5-5` | 70 | 97,810 | 44,668 | 3,092.3 ms | 0 | 0 | `$0.032115` |
| `optimized` | S2 | `anthropic/claude-sonnet-5-5` | 5 | 8,519 | 6,199 | 8,396.7 ms | 0 | 0 | `$0.079028` |

*(Combined `optimized` share: `anthropic/claude-haiku-5-5` handled 84 of 89 calls for `$0.036067` [31.3% of spend]; `anthropic/claude-sonnet-5-5` handled only the 5 adaptive deep-verification calls on `S2-08`, `S2-09`, `S2-10`, `S2-13`, and `S2-14` for `$0.079028` [68.7% of spend]. Live runtime per-model metrics are also served dynamically at `GET /api/v1/telemetry/summary`.)*

- **Quality Guardrail Confirmation:** The optimized configuration cuts total evaluation cost by **81.2%** (and S2 average call latency by **10.6%**) while maintaining **100.0% pass rate** on S1 (`15/15`), S2 `dev` (`10/10`), and S2 `extended` (`4/4`), comfortably above the **85.0%** quality pass threshold and with **0%** unsupported/fabricated citations.

---

## 6. Known Evaluation Limitations
- **Author-written synthetic dataset & saturation (`29/29`):** All 29 cases (including the 4 post-v1 `extended` cases `S2-11`..`S2-14`) were authored by the same developer over clean synthetic evidence records, which is why both `baseline` and `optimized` saturate at `100%`. Production deployment requires an independently authored, continuously refreshed regression suite (50–100+ real/anonymized noisy incidents with partial logs and multi-service cascades).
- **Lexical concept-group grading proxy:** S2 `root_cause_accuracy` uses required multi-concept phrase groups (`root_cause_required_concepts`) plus verified citation checks; while much stricter than single-keyword matching, it remains a deterministic lexical proxy rather than full causal-equivalence verification (supplementing with calibrated LLM-as-judge or human SME review is a natural next step).
