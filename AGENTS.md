# AGENTS.md — AccessCore AI Enablement Platform

Repo-scoped engineering instructions for AI coding agents working in this repository.

## Project Overview
AccessCore is a 100% synthetic, non-confidential cloud access-gateway engineering operations platform implementing two AI scenarios on a shared FastAPI control plane, durable LangGraph state store, centralized LiteLLM gateway, and deterministic evaluation harness:

- **Primary (S1 — Durable Engineering Change Workflow):** `src/accesscore/workflows/change_intake.py` — LangGraph state machine (`SqliteSaver` locally / `PostgresSaver` when `DATABASE_URL` starts with `postgresql://`) with idempotency, LiteLLM risk classification, deterministic enterprise policy floor, async background mode (`HTTP 202` + live streaming), bounded retries + `FAILED` state, canary verification, and durable `interrupt()` human approval with expiry/rejection/restart resume.
- **Secondary (S2 — Evidence-Based Incident Investigator):** `src/accesscore/agents/incident_investigator.py` — structured parsing, explicit planning, bounded native LiteLLM `tool_calls` across 4 read-only synthetic sources (`src/accesscore/tools/evidence_sources.py`), deterministic cross-source coverage floor, competing hypotheses, code-enforced citation anti-fabrication verifier, calibrated abstention/escalation, and human-reviewed (never auto-executed) remediation.

## Non-Negotiable Architecture Invariants
1. **Single Model-Access Boundary (LiteLLM Only):** `src/accesscore/gateway.py` is the **only** module under `src/` allowed to import `litellm` or any model provider SDK. Model names, token pricing, fallbacks, context limits, and profiles live exclusively in `config/models.yaml`.
2. **Probabilistic vs. Deterministic Separation:**
   - S1: AI classification enriches metadata, but `evaluate_deterministic_policy()` owns prohibited-operation blocks, tier-0 production risk floors, and mandatory human approval.
   - S2: All investigation tools are strictly read-only. `enforce_groundedness_and_authority()` deterministically verifies every cited `evidence_id` against tool outputs, enforces cross-source corroboration, gates abstention/escalation, and locks `auto_executed=False`.
3. **100% Synthetic Data & Zero Committed Secrets:** Never add confidential, customer, or production data. Never commit `.env`, API keys, or credentials. Keep cumulative live LLM spend within `SPEND_CAP_USD` (`$15.00` default).
4. **Database Thread Safety:** Keep `StateStore`'s operational connection (`_conn` guarded by `RLock`) separate from LangGraph's checkpointer connection (`_ckpt_conn`).

## Verification & Development Commands
Run the single verification harness before every commit — all 6 gates must pass:

```bash
./check
```

`./check` enforces: (1) secret & `.env` scan, (2) Python AST check for the LiteLLM single-call-site invariant, (3) `config/models.yaml` schema validation, (4) `ruff check`, (5) full `pytest` suite, and (6) ≥10 eval cases per scenario.

Common commands:
```bash
uv sync --python 3.12                                              # Install pinned deps
uv run uvicorn accesscore.api:app --host 127.0.0.1 --port 8000     # Local API + Control Plane UI
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
uv run python -m evals.run_evals --mode live --profiles baseline optimized
```

## Operational Boundaries
Confirm explicitly before executing irreversible or external actions: pushing to remote repositories, rewriting published git history, provisioning/modifying/deleting Azure resources (`infra/deploy-azure.sh`, `infra/teardown-azure.sh`), or raising `SPEND_CAP_USD`.
