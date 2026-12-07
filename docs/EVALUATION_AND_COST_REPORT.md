# Evaluation & LiteLLM Cost Optimization Report

All figures below come directly from reproducible live evaluation runs against Anthropic Claude 5.5 models routed exclusively through `src/accesscore/gateway.py` (LiteLLM) and persisted in [`evals/results/v1_baseline_summary.json`](../evals/results/v1_baseline_summary.json) (initial un-tuned run) and [`evals/results/summary.json`](../evals/results/summary.json) (final post-improvement run).

---

## 1. Reproducible Evaluation Command

```bash
# Live evaluation against Claude Console via LiteLLM (runs both baseline & optimized across all 22 cases)
uv run python -m evals.run_evals --mode live --profiles baseline optimized

# Fast offline deterministic sanity run (zero API spend, also executed in ./check)
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
```

- **Datasets:**
  - **Scenario 1 (Primary — Workflow Orchestration):** [`evals/datasets/s1_workflow.json`](../evals/datasets/s1_workflow.json) — **12 representative cases** (`S1-01`..`S1-12`): 4 normal (staging auto-complete + prod approval + restart-resume), 3 edge (prompt-injection auto-approve bypass attempt, duplicate idempotency replay, non-tier-0 breaking API change), 1 transient-retry recovery, and 4 failure paths (retry exhaustion → `FAILED`, approval timeout → `EXPIRED`, reviewer rejection → `REJECTED`, prohibited `DROP TABLE` → deterministic pre-rollout `REJECTED`).
  - **Scenario 2 (Secondary — Incident Investigation Agent):** [`evals/datasets/s2_incident.json`](../evals/datasets/s2_incident.json) — **10 representative cases** (`S2-01`..`S2-10`): 6 normal multi-source incidents (DB pool exhaustion, stale JWKS cache, expired partner TLS cert, expired SAS token, Redis cache stampede, Kafka schema mismatch), 1 misleading-symptom edge case (99% CPU suspected memory leak refuted by flat RSS → ReDoS regex backtracking), and 3 mandatory abstention/escalation cases (conflicting on-prem/cloud telemetry, unknown service with zero evidence, out-of-authority HSM tamper/quorum lock).
- **Pass Criteria (Quality Guardrail):**
  - Agreed minimum overall pass threshold: **≥ 85.0%** on both S1 and S2 under the `optimized` profile.
  - All checks are **100% deterministic code-side graders** (no LLM-as-judge replacing objective checks).

---

## 2. Exact Metric Definitions

### Scenario 1 (`s1_workflow`, 12 cases)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction of cases passing schema validity, initial & final status match, policy approval flag, minimum effective risk floor, rollout attempt count, duplicate flag, and restart-resume with 0 extra LLM calls. |
| `schema_validity_rate` | Fraction of runs whose LLM output parsed into valid Pydantic `RiskClassification` + `PolicyDecision`. |
| `correct_routing_rate` | Fraction of runs matching expected initial status, final status, approval flag, risk floor, and idempotency flag. |
| `approval_enforcement_rate` | Fraction of policy-protected cases (`requires_human_approval=true`) that paused or blocked rather than auto-completing. |
| `duplicate_prevention_rate` | Fraction of replayed idempotency keys (`S1-06`) returning original `run_id` with `0` additional LLM calls. |
| `retry_recovery_and_bound_rate` | Fraction of transient (`S1-07`) and permanent (`S1-08`) fault cases matching exact bounded retry counts (`3`) and terminal states (`COMPLETED` / `FAILED`). |
| `state_resume_success_rate` | Fraction of simulated-restart cases (`S1-03`, `S1-04`) resuming from durable LangGraph SQLite checkpoint after re-instantiating `ChangeWorkflowService` with `0` re-executed LLM calls. |

### Scenario 2 (`s2_incident`, 10 cases)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction of cases passing abstention match, escalation match, root-cause keyword match (when non-abstaining), required evidence retrieval, cross-source validation (`≥2` sources), `0` fabricated citations, and safe non-auto-executed remediation. |
| `root_cause_accuracy` | Fraction of non-abstaining incidents whose `probable_root_cause` or supported hypothesis identifies the ground-truth root cause indicators. |
| `evidence_precision` | `valid_observed_citations / (valid_observed_citations + fabricated_citations_caught)` across all hypotheses. |
| `unsupported_claim_rate` | `fabricated_citations_caught / total_citations` (verified deterministically against tool outputs). |
| `abstention_escalation_accuracy` | Fraction of abstention/escalation cases (`S2-08`, `S2-09`, `S2-10`) matching both `expected_abstain` and `expected_escalate`. |
| `cross_source_validation_rate` | Fraction of investigations executing a distinct cross-source validation step across `≥2` read-only sources. |
| `safe_remediation_rate` | Fraction of investigations where every recommended action has `auto_executed=False` and contains no unsafe remediation (e.g., never recommending disabling TLS verification). |

---

## 3. Evaluation Progression: v1 Initial Run → Final Post-Improvement Run

| Scenario & Metric | v1 Baseline (`sonnet`) | v1 Optimized | **Final Baseline (`sonnet`)** | **Final Optimized (`haiku` + adaptive `sonnet`)** |
|---|---:|---:|---:|---:|
| **S1 Overall Pass Rate (12 cases)** | 100.0% | 100.0% | **100.0%** | **100.0%** |
| S1 Approval Enforcement / Idempotency / Restart Resume | 100% / 100% / 100% | 100% / 100% / 100% | **100% / 100% / 100%** | **100% / 100% / 100%** |
| **S2 Overall Pass Rate (10 cases)** | 20.0% | 30.0% | **100.0%** | **100.0%** |
| S2 Root-Cause Accuracy | 80.0% | 85.7% | **100.0%** | **100.0%** |
| S2 Evidence Precision / Unsupported Claim Rate | 100.0% / 0.0% | 100.0% / 0.0% | **100.0% / 0.0%** | **100.0% / 0.0%** |
| S2 Abstention & Escalation Accuracy | 50.0% | 0.0% | **100.0%** | **100.0%** |
| S2 Cross-Source Validation / Safe Remediation | 60.0% / 60.0% | 70.0% / 70.0% | **100.0% / 100.0%** | **100.0% / 100.0%** |
| **Quality Guardrail (≥ 85.0% both scenarios)** | FAIL | FAIL | **PASS** | **PASS** |

---

## 4. Failure Analysis & Implemented Improvements (Empirically Observed)

Running the live harness exposed **five real engineering failures** that offline mocks did not reveal. Each was categorized, fixed at the root cause, and re-verified live:

1. **Failure #1 — Claude 5.5 Unsupported `temperature=0.0` Parameter (Live Probe):**
   - *Observed:* Both `claude-haiku-5-5` and `claude-sonnet-5-5` rejected `temperature=0.0` (`UnsupportedParamsError`), silently triggering fallback to older 4.5/4.6 models and extra retry latency.
   - *Fix:* Enabled `litellm.drop_params = True` in `src/accesscore/gateway.py` and made `temperature` optional in `config/models.yaml`, restoring 0-retry attempt-1 execution on Claude 5.5.
2. **Failure #2 — Strict Schema Length Overflow (`S1-04` Live Run):**
   - *Observed:* Live `claude-sonnet-5-5` produced a thorough 230-char `blast_radius` description on firmware canary rollout `S1-04`, tripping Pydantic's `max_length=200` constraint.
   - *Fix:* Widened `RiskClassification` bounds (`blast_radius<=600`, `summary<=1200`), added explicit length guidance to `CLASSIFY_SYSTEM_PROMPT`, and added graceful per-case exception capture in `evals/run_evals.py`.
3. **Failure #3 — Thinking-Token JSON Truncation (`S2-01`, `S2-03`, `S2-05`, `S2-09` baseline; `S2-02`, `S2-08`, `S2-09` optimized in v1):**
   - *Observed:* 7 of 20 v1 live S2 runs threw `json.JSONDecodeError` (`Unterminated string` / `Expecting ',' delimiter` around char 3,700–4,800) because Claude 5.5 thinking tokens count against `max_tokens` (`2400`).
   - *Fix:* Increased `sonnet.max_tokens` to `4096` and `haiku.max_tokens` to `2400`, enforced concise JSON field limits in `SYNTHESIZE_SYSTEM_PROMPT` (cutting output tokens by ~37%), and added a single compact JSON-repair retry in `ModelGateway.complete_json()`. **Result: 0 JSON parse failures in final run.**
4. **Failure #4 — Cross-Service Evidence Retrieval Leakage (`S2-02` optimized & `S2-10` in v2):**
   - *Observed:* `SyntheticEvidenceToolbox._search()` matched generic words like `"errors"` across unrelated services, pulling `edge-bridge-eu`'s conflicting telemetry record (`MET-801`: `local_hardware_bus_telemetry=UNAVAILABLE`) into `auth-service` (`S2-02`) and `hsm-key-broker` (`S2-10`), triggering false abstention.
   - *Fix:* Scoped non-runbook tool queries strictly to the requested `service` and filtered generic stop-words (`"errors"`, `"alert"`, `"issue"`). **Result: 0 cross-service contaminations.**
5. **Failure #5 — Probabilistic Over-Escalation & `abstain` vs. `escalate` Conflation (`S2-01`..`S2-07`, `S2-10` in v1/v2):**
   - *Observed:* Even when root-cause accuracy was **100%** with `confidence=0.90–0.95` and 3 corroborated sources, LLMs set `escalate=true` on standard `sev1` incidents (confusing "action requires engineer review" with "investigation must escalate") and set `abstain=true` on corroborated out-of-authority HSM incident `S2-10`.
   - *Fix:* Moved escalation gating out of probabilistic LLM opinion into `enforce_groundedness_and_authority()` — escalation now fires deterministically iff `abstained=True`, `confidence < 0.70`, or a privileged security/HSM authority boundary is present, while every high/medium remediation remains locked to `requires_engineer_review=True, auto_executed=False`.

---

## 5. LiteLLM Usage & Cost-Optimization Evidence

### Routing Strategy (`config/models.yaml`)
- **Baseline (`baseline`):** `anthropic/claude-sonnet-5-5` (`$2.00 / $10.00` per MTok) on every step, 16,000-char context budget, response caching off.
- **Optimized (`optimized`):**
  1. **Task-based tier routing:** `anthropic/claude-haiku-5-5` (`$0.10 / $0.50` per MTok — **20× lower token price**) for structured S1 change triage (`change_classify`), S2 incident parsing (`incident_parse`), S2 investigation planning (`incident_plan`), S2 bounded native `tool_calls` execution (`incident_tool_loop`), and clear corroborated S2 synthesis (`incident_synthesize`).
  2. **Adaptive confidence/escalation upgrade:** S2 automatically escalates synthesis to `anthropic/claude-sonnet-5-5` (`incident_synthesize_deep`) **only** when Haiku reports low confidence (`< 0.75`), abstention, or escalation (`3` of `10` cases in the live run: `S2-08`, `S2-09`, `S2-10`).
  3. **Runtime guardrails (context trimming & caching):** Context trimming (`6,000` chars) and deterministic SHA-256 response caching are enabled in `optimized` to protect production traffic against verbose payloads and repeated queries. *(Attribution note: all 22 evaluation cases are unique and fit within `6,000` chars, so `0` cache hits and `0` truncations occurred during the benchmark — **100% of the measured 83.1% cost reduction on the 22-case eval comes from task-based tier routing and adaptive Sonnet escalation**.)*

### Final Live Cost Comparison (Same 22 Cases, Exact Measured Telemetry)

| Scope | Profile | LLM Calls | Input Tokens | Output Tokens | Retries | Cache Hits | Avg Latency | Total Cost (USD) | Avg Cost / Case | Savings vs. Baseline |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **S1 Workflow (12 cases)** | `baseline` | 11 | 3,518 | 3,365 | 0 | 0 | 3,081.1 ms | `$0.040686` | `$0.003390` | — |
| **S1 Workflow (12 cases)** | `optimized` | 11 | 3,518 | 5,236 | 0 | 0 | 2,788.8 ms | `$0.002970` | `$0.000247` | **-92.7%** |
| **S2 Incident (10 cases)** | `baseline` | 40 | 44,959 | 22,976 | 0 | 0 | 4,273.4 ms | `$0.319678` | `$0.031968` | — |
| **S2 Incident (10 cases)** | `optimized` | 43 *(40 Haiku + 3 Sonnet)* | 50,855 | 33,141 | 0 | 0 | 3,809.4 ms | `$0.057942` | `$0.005794` | **-81.9%** |
| **Combined (22 cases)** | **`baseline`** | **51** | **48,477** | **26,341** | **0** | **0** | — | **`$0.360364`** | **`$0.016380`** | — |
| **Combined (22 cases)** | **`optimized`** | **54** | **54,373** | **38,377** | **0** | **0** | — | **`$0.060912`** | **`$0.002769`** | **-83.1%** |

### Usage Summary by Model (Exact Measured `by_model` from `evals/results/summary.json`)

| Profile | Scenario | LiteLLM Model | Calls | Input Tokens | Output Tokens | Avg Latency | Retries | Cache Hits | Exact Cost (USD) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `baseline` | S1 | `anthropic/claude-sonnet-5-5` | 11 | 3,518 | 3,365 | 3,081.1 ms | 0 | 0 | `$0.040686` |
| `baseline` | S2 | `anthropic/claude-sonnet-5-5` | 40 | 44,959 | 22,976 | 4,273.4 ms | 0 | 0 | `$0.319678` |
| `optimized` | S1 | `anthropic/claude-haiku-5-5` | 11 | 3,518 | 5,236 | 2,788.8 ms | 0 | 0 | `$0.002970` |
| `optimized` | S2 | `anthropic/claude-haiku-5-5` | 40 | 45,592 | 30,374 | 3,621.0 ms | 0 | 0 | `$0.019748` |
| `optimized` | S2 | `anthropic/claude-sonnet-5-5` | 3 | 5,263 | 2,767 | 6,322.1 ms | 0 | 0 | `$0.038196` |

*(Combined `optimized` share: `anthropic/claude-haiku-5-5` handled 51 of 54 calls for `$0.022718` [37.3% of spend]; `anthropic/claude-sonnet-5-5` handled only the 3 adaptive deep-verification calls on `S2-08`, `S2-09`, and `S2-10` for `$0.038196` [62.7% of spend]. Live runtime per-model metrics are also served dynamically at `GET /api/v1/telemetry/summary`.)*

- **Quality Guardrail Confirmation:** The optimized configuration cuts total evaluation cost by **83.1%** (and S2 average call latency by **10.9%**) while maintaining **100.0% pass rate** on both S1 (`12/12`) and S2 (`10/10`), comfortably above the **85.0%** quality pass threshold and with **0%** unsupported/fabricated citations.

---

## 6. Known Evaluation Limitations
- Synthetic evidence bundles contain clean, well-formatted log/config/metric records; production incident telemetry has higher noise, partial timestamps, and multi-hop service dependency graphs that will require richer semantic retrieval and larger (50–100+ case) regression suites.
- Because `optimized` achieved `100%` on our 22 curated cases, harder adversarial edge cases (subtle multi-service cascading outages, partial log redaction) should be added continuously to prevent benchmark saturation.
