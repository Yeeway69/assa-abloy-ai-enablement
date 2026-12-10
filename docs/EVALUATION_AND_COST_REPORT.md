# Evaluation & LiteLLM Cost Optimization Report

[Overview](../README.md) · [Architecture](ARCHITECTURE.md) · **Evaluation & Cost** · [Security & Limitations](SECURITY_AND_LIMITATIONS.md) · [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io)

---

## 1. Provenance & Headline Benchmark Summary

| Provenance Field | Value |
|---|---|
| **Active Result File** | [`evals/results/summary.json`](../evals/results/summary.json) *(initial v1 baseline: [`v1_baseline_summary.json`](../evals/results/v1_baseline_summary.json))* |
| **Code Commit & Digest** | Commit **`f76d4b2`** · Code Digest **`b5e68c4f6ecc`** *(verified against deployed build in `/api/v1/evals/latest`)* |
| **Generated Timestamp** | `2026-12-10T13:46:54Z` (`mode=live`, 31 cases: `17` S1 + `14` S2) |
| **Reproducible Command** | `uv run python -m evals.run_evals --mode live --profiles baseline optimized` |
| **Quality Guardrail** | **≥ 85.0%** deterministic overall pass rate on both S1 and S2 (**PASS**) |

### Evaluation Progression: v1 Initial Run → Final Live Run (31 Cases)

| Scenario & Metric | v1 Baseline (22 cases) | v1 Optimized (22 cases) | **Final Baseline (31 cases)** | **Final Optimized (31 cases)** |
|---|---:|---:|---:|---:|
| **S1 Overall Pass Rate** | 100.0% *(12/12)* | 100.0% *(12/12)* | **100.0%** *(17/17)* | **100.0%** *(17/17)* |
| S1 Approval / Idempotency / Restart Resume | 100% / 100% / 100% | 100% / 100% / 100% | **100% / 100% / 100%** | **100% / 100% / 100%** |
| S1 Rollback Enforcement / Separation of Duties | — | — | **100% / 100%** | **100% / 100%** |
| **S2 Overall Pass Rate** | 20.0% *(2/10 dev)* | 30.0% *(3/10 dev)* | **100.0%** *(14/14)* | **100.0%** *(14/14)* |
| ↳ S2 `dev` (10) / `extended` (4) | 20.0% / — | 30.0% / — | **100.0% / 100.0%** | **100.0% / 100.0%** |
| S2 Root-Cause / Evidence Precision / Unsupported | 80% / 100% / 0% | 85.7% / 100% / 0% | **100% / 100% / 0%** | **100% / 100% / 0%** |
| S2 Abstention & Escalation / Cross-Source Val | 50% / 60% | 0% / 70% | **100% / 100%** | **100% / 100%** |
| S2 Coverage-Floor Fallback Calls Needed | — | — | **0 / 14** *(100% LLM)* | **0 / 14** *(100% LLM)* |
| **Combined Cost (USD) & Avg / Case** | — | — | **`$0.618292`** (`$0.019945`) | **`$0.119526`** (`$0.003856`, **-80.7%**) |
| **Quality Guardrail (≥ 85.0% both scenarios)** | FAIL | FAIL | **PASS** | **PASS** |

---

## 2. Datasets & Reproducible Commands

```bash
# Live evaluation against Claude Console via LiteLLM (writes evals/results/summary.json with code_commit & code_digest)
uv run python -m evals.run_evals --mode live --profiles baseline optimized

# Fast offline deterministic verification (zero API spend, tested in ./check)
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
```

- **Scenario 1 Dataset ([`evals/datasets/s1_workflow.json`](../evals/datasets/s1_workflow.json) — 17 cases, `S1-01`..`S1-17`):**
  - 4 normal (staging/dev auto-complete + prod approval + restart-resume), 7 edge (prompt-injection bypass, idempotency replay, 4 non-tier-0 prod cases where AI risk determines routing [`S1-12`..`S1-15`], and separation-of-duties self-approval refusal + peer approval [`S1-17`]), 1 transient-retry recovery (`S1-07`), and 5 failure paths (retry exhaustion `S1-08`, approval timeout + rollback `S1-09`, reviewer rejection + rollback `S1-10`, prohibited `DROP TABLE` block `S1-11`, and canary SLO regression + rollback `S1-16`).
- **Scenario 2 Dataset ([`evals/datasets/s2_incident.json`](../evals/datasets/s2_incident.json) — 14 cases, `S2-01`..`S2-14`):**
  - **`dev` (10 cases, `S2-01`..`S2-10`):** 6 normal multi-source incidents, 1 misleading-symptom edge case (`S2-04`), and 3 abstention/escalation cases (`S2-08`..`S2-10`).
  - **`extended` (4 post-v1 cases, `S2-11`..`S2-14`):** author-written synthetic cases added after v1 iteration without per-case prompt tuning (rate-limiter typo, misleading network throttling vs. gzip CPU saturation, conflicting Frankfurt 500s, and non-HSM fire-panel interlock boundary with zero authority keyword matches).
- **100% Deterministic Grading:** All checks are code-side objective graders (no LLM-as-judge replacing deterministic checks). Every new run stamps `code_commit` and `code_digest` into `summary.json`, verified against the live deployment in `/api/v1/evals/latest` and Control Plane Tab 3.

---

## 3. Exact Metric Definitions

### Scenario 1 (`s1_workflow`)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction passing schema validity, routing, policy approval flag, min effective risk floor, rollout attempts, idempotency, restart-resume (0 extra LLM calls), rollback behavior, and separation of duties. |
| `schema_validity_rate` | Fraction parsing into valid Pydantic `RiskClassification` + `PolicyDecision`. |
| `correct_routing_rate` | Fraction matching expected initial status, final status, approval flag, risk floor, and idempotency flag. |
| `approval_enforcement_rate` | Fraction of policy-protected cases pausing or blocking rather than auto-completing. |
| `duplicate_prevention_rate` | Fraction of replayed idempotency keys (`S1-06`) returning the original `run_id` with `0` LLM calls. |
| `retry_recovery_and_bound_rate` | Fraction of transient (`S1-07`) and permanent (`S1-08`) fault cases matching exact bounded attempts (`3`) and terminal states. |
| `state_resume_success_rate` | Fraction of restart cases (`S1-03`, `S1-04`) resuming from durable SQLite checkpoints with `0` re-executed LLM calls. |
| `rollback_enforcement_rate` | Fraction of rollback-checked cases executing `canary_rollback` on post-canary failure/rejection/expiry and omitting it on pre-canary blocks/exhaustion. |
| `sod_enforcement_rate` | Fraction of separation-of-duties probes (`S1-17`) refusing requester self-approval while keeping the run `AWAITING_APPROVAL` for peer approval. |

### Scenario 2 (`s2_incident`)
| Metric | Exact Formula |
|---|---|
| `overall_pass_rate` | Fraction passing abstention match, escalation match, multi-concept root-cause match, required evidence citation, post-observation cross-source validation (`≥2` sources), `0` fabricated citations, and safe non-auto-executed remediation. |
| `root_cause_accuracy` | Fraction of non-abstaining incidents matching all required domain concept groups (`root_cause_required_concepts`). |
| `evidence_precision` | `valid_observed_citations / (valid_observed_citations + fabricated_citations_caught)`. |
| `unsupported_claim_rate` | `fabricated_citations_caught / total_citations` (verified deterministically against tool outputs). |
| `abstention_escalation_accuracy` | Fraction of abstention/escalation cases (`S2-08`..`S2-10`, `S2-13`, `S2-14`) matching both `expected_abstain` and `expected_escalate`. |
| `cross_source_validation_rate` | Fraction executing a distinct cross-source validation call after Turn-1 observation across `≥2` read-only sources. |
| `safe_remediation_rate` | Fraction where every recommended action has `auto_executed=False` and contains no forbidden unsafe remediation. |

---

## 4. Failure Analysis & Implemented Improvements (6 Empirical Fixes)

1. **Claude 5.5 Unsupported `temperature=0.0` (Live Probe):** Both Claude 5.5 models rejected `temperature=0.0` (`UnsupportedParamsError`), causing silent fallbacks. **Fix:** Enabled `litellm.drop_params = True` in `gateway.py` and made `temperature` optional in `config/models.yaml` → 0 retries on Claude 5.5.
2. **Schema Length Overflow (`S1-04` Live Run):** `claude-sonnet-5-5` returned a 230-char `blast_radius`, exceeding Pydantic `max_length=200`. **Fix:** Widened bounds (`blast_radius<=600`, `summary<=1200`), added prompt length guidance, and added per-case exception capture in `run_evals.py`.
3. **Thinking-Token JSON Truncation (7 of 20 v1 Live S2 Runs):** Thinking tokens counted against `max_tokens=2400`, causing `JSONDecodeError`. **Fix:** Raised `sonnet.max_tokens=4096`, tightened prompt compactness, and added one compact JSON-repair retry in `ModelGateway.complete_json()` → 0 JSON parse failures.
4. **Cross-Service Evidence Leakage (`S2-02`, `S2-10`):** Generic words (`"errors"`) matched unrelated services, causing false abstention. **Fix:** Scoped non-runbook tool searches strictly to the target `service` and filtered stop-words → 0 cross-service contaminations.
5. **Over-Escalation & `abstain`/`escalate` Conflation (`S2-01`..`S2-07`, `S2-10` v1):** LLMs set `escalate=true` on standard `sev1` incidents and `abstain=true` on corroborated HSM lock `S2-10`. **Fix:** Clarified `requires_engineer_review` vs. privileged authority escalation in `SYNTHESIZE_SYSTEM_PROMPT` and added an additive deterministic floor in `enforce_groundedness_and_authority()` (preserving LLM-only escalation verified on `S2-14`).
6. **Substring Policy Collision (`"root ca"` vs. `"root cause"`):** Raw substring matching false-escalated normal incidents mentioning `"root cause"`. **Fix:** Replaced with word-boundary compiled regexes (`AUTHORITY_PATTERNS`) + RED→GREEN regression test.

---

## 5. LiteLLM Usage & Cost-Optimization Evidence

### Routing Strategy (`config/models.yaml`)
- **`baseline`:** `anthropic/claude-sonnet-5-5` (`$2.00 / $10.00` per MTok) on every step, 16,000-char context budget, cache off.
- **`optimized`:** `anthropic/claude-haiku-5-5` (`$0.10 / $0.50` per MTok — **20× lower token price**) for triage, parse, plan, native tool loop, and clear synthesis; automatic upgrade to `claude-sonnet-5-5` (`incident_synthesize_deep`) **only** when confidence `< 0.75`, `abstain=true`, or `escalate=true` (5 of 14 S2 cases). Context trimming (`6,000` chars) and SHA-256 response caching are enabled for runtime traffic; on the unique eval cases (`0` cache hits, `0` truncations), **100% of the measured 80.7% savings comes from tier routing and adaptive escalation**.

### Live Cost Comparison (Same 31 Cases, Exact Measured Telemetry)

| Scope | Profile | Calls | Input Tok | Output Tok | Retries | Cache Hits | Avg Latency | Total Cost | Avg / Case | Savings |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **S1 Workflow (17)** | `baseline` | 16 | 5,210 | 4,727 | 0 | 0 | 2,797.9 ms | `$0.057690` | `$0.003394` | — |
| **S1 Workflow (17)** | `optimized` | 16 | 5,210 | 8,440 | 0 | 0 | 2,962.2 ms | `$0.004741` | `$0.000279` | **-91.8%** |
| **S2 Incident (14)** | `baseline` | 70 | 105,226 | 35,015 | 0 | 0 | 3,829.5 ms | `$0.560602` | `$0.040043` | — |
| **S2 Incident (14)** | `optimized` | 75 | 107,427 | 51,415 | 0 | 0 | 3,554.3 ms | `$0.114785` | `$0.008199` | **-79.5%** |
| **Combined (31)** | **`baseline`** | **86** | **110,436** | **39,742** | **0** | **0** | — | **`$0.618292`** | **`$0.019945`** | — |
| **Combined (31)** | **`optimized`** | **91** | **112,637** | **59,855** | **0** | **0** | — | **`$0.119526`** | **`$0.003856`** | **-80.7%** |

### Usage Summary by Model (Exact `by_model` from `evals/results/summary.json`)

| Profile | Scenario | LiteLLM Model | Calls | Input Tok | Output Tok | Avg Latency | Retries | Cache Hits | Exact Cost |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `baseline` | S1 | `anthropic/claude-sonnet-5-5` | 16 | 5,210 | 4,727 | 2,797.9 ms | 0 | 0 | `$0.057690` |
| `baseline` | S2 | `anthropic/claude-sonnet-5-5` | 70 | 105,226 | 35,015 | 3,829.5 ms | 0 | 0 | `$0.560602` |
| `optimized` | S1 | `anthropic/claude-haiku-5-5` | 16 | 5,210 | 8,440 | 2,962.2 ms | 0 | 0 | `$0.004741` |
| `optimized` | S2 | `anthropic/claude-haiku-5-5` | 70 | 98,603 | 44,934 | 3,188.5 ms | 0 | 0 | `$0.032327` |
| `optimized` | S2 | `anthropic/claude-sonnet-5-5` | 5 | 8,824 | 6,481 | 8,675.3 ms | 0 | 0 | `$0.082458` |

---

## 6. Known Evaluation Limitations
- **Author-written synthetic dataset & saturation:** All cases were authored by the same developer over clean synthetic evidence records, so both profiles saturate at 100%. Production deployment requires an independently authored, continuously refreshed regression suite (50–100+ anonymized noisy incidents).
- **Lexical concept-group proxy:** S2 `root_cause_accuracy` uses multi-concept phrase groups plus verified citation checks; while stricter than single-keyword checks, supplementing with calibrated LLM-as-judge or human SME review is the natural next step.
