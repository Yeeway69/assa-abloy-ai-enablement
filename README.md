# AccessCore — AI Enablement Platform

Hands-on technical assessment for **ASSA ABLOY — AI Enablement Engineer**.

All workflows, incidents, logs, configs, metrics, and runbooks in this repository belong to **AccessCore**, a **100% synthetic, non-confidential** fictional cloud access-control platform.

**Live Microsoft Azure Deployment:**
- **Web Control Plane (Single URL):** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io
- **Health Endpoint:** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io/health
- **Interactive OpenAPI Docs:** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io/docs
- **GitHub Repository & CI:** https://github.com/Yeeway69/assa-abloy-ai-enablement

---

## Selected Scenarios & Depth Split

| Role | Scenario | What Is Demonstrated |
|---|---|---|
| **Primary (Full Depth)** | **Scenario 1 — AI Workflow Orchestration** | Durable engineering change & rollout intake workflow using **LangGraph** (`SqliteSaver` locally / `PostgresSaver` on Azure), deterministic schema validation & idempotency guard, LiteLLM risk classification, deterministic enterprise policy floor (AI cannot bypass approvals), non-blocking `async_mode=true` (`HTTP 202` + live stage streaming), bounded exponential-backoff retries + terminal `FAILED` state, automated canary verification (with fault-injectable canary regression), compensating `canary_rollback` on post-canary failure/rejection/expiry, and durable LangGraph `interrupt()` human approval with separation-of-duties enforcement (requester cannot approve their own change, HTTP `403`), automatic on-read expiry reconciliation (`EXPIRED` across both app state and LangGraph checkpointer), rejection (`REJECTED`), per-stage server instance attribution, and zero-re-execution checkpoint resume across process restarts. |
| **Secondary (Focused End-to-End)** | **Scenario 2 — AI Incident Investigation Agent** | Evidence-based incident investigator using a bounded multi-turn **native LiteLLM `tool_calls`** loop across **4 read-only synthetic sources** (application logs, service config/code, telemetry metrics, runbooks) guided by explicit investigation plans, requiring genuine post-observation cross-source validation backed by a minimal `≥2`-source coverage floor, competing hypotheses with supporting & contradicting evidence, a **code-enforced anti-fabrication citation verifier**, calibrated **abstention & escalation** on insufficient/conflicting/out-of-authority incidents, and human-reviewed (never auto-executed) remediation recommendations. |

Both scenarios share a single **FastAPI REST API & Web Control Plane**, a single **centralized LiteLLM `ModelGateway`**, a dual-backend **durable `StateStore`**, structured trace logging, and one **reproducible evaluation harness**.

---

## Verified Benchmark Snapshot (Live Claude 5.5 via LiteLLM)

Evaluated across **29 cases** (`15` S1 + `14` S2: `10` core dev + `4` post-v1 extended cases) comparing `baseline` (`claude-sonnet-5-5` on every step) vs. `optimized` (`claude-haiku-5-5` for triage/parse/plan/native tool loop/clear synthesis + adaptive `claude-sonnet-5-5` escalation on low-confidence/conflicting/out-of-authority cases, with context trimming & caching configured for runtime traffic):

| Metric | Baseline (`sonnet`) | Optimized (`haiku` + adaptive `sonnet`) | Delta |
|---|---:|---:|---:|
| **S1 Workflow Pass Rate (15 cases)** | 100.0% | **100.0%** | +0.0% (preserved) |
| **S2 Incident Pass Rate (10 dev + 4 extended)** | 100.0% *(10/10 dev, 4/4 ext)* | **100.0%** *(10/10 dev, 4/4 ext)* | +0.0% (preserved) |
| **S2 Evidence Precision / Fabricated Citations** | 100.0% / 0.0% | **100.0% / 0.0%** | Zero hallucinations |
| **Combined 29-Case Cost (USD)** | `$0.611020` | **`$0.115095`** | **-81.2% cost** |
| **Avg Cost per Case (USD)** | `$0.021070` | **`$0.003969`** | **5.3× cheaper** |

Full v1 → final failure analysis (6 empirically caught failures & fixes) and per-model usage breakdown: [`docs/EVALUATION_AND_COST_REPORT.md`](docs/EVALUATION_AND_COST_REPORT.md).

---

## Required Deliverables Map

- **Architecture & Data-Flow Diagrams:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- **Evaluation Report & LiteLLM Cost Report:** [`docs/EVALUATION_AND_COST_REPORT.md`](docs/EVALUATION_AND_COST_REPORT.md)
- **Security Note, Known Limitations & Scaling Plan:** [`docs/SECURITY_AND_LIMITATIONS.md`](docs/SECURITY_AND_LIMITATIONS.md)
- **Externalized LiteLLM Routing Config:** [`config/models.yaml`](config/models.yaml)
- **Evaluation Datasets & Reproducible Runner:** [`evals/datasets/`](evals/datasets/), [`evals/run_evals.py`](evals/run_evals.py), [`evals/results/summary.json`](evals/results/summary.json)
- **Azure Deployment & Teardown Scripts:** [`Dockerfile`](Dockerfile), [`infra/deploy-azure.sh`](infra/deploy-azure.sh), [`infra/teardown-azure.sh`](infra/teardown-azure.sh)

---

## Prerequisites

- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/) (for local execution & tests)
- **Anthropic Claude Console API key** (`ANTHROPIC_API_KEY`, routed through LiteLLM)
- **Azure CLI (`az`) with `containerapp` extension** (only required for cloud deployment — **no local Docker needed**; container images build in GitHub Actions and publish to GHCR)

---

## Local Setup & Running

```bash
# 1. Install pinned dependencies into .venv
uv sync --python 3.12

# 2. Configure local environment (never commit .env)
cp .env.example .env
# Edit .env and set ANTHROPIC_API_KEY=<your-key>

# 3. Run all verification gates (secrets, LiteLLM boundary AST check, config, ruff, pytest, eval datasets)
./check

# 4. Launch FastAPI + single-URL Web Control Plane locally
uv run uvicorn accesscore.api:app --host 127.0.0.1 --port 8000 --reload
# Open http://127.0.0.1:8000 (Web Control Plane) or http://127.0.0.1:8000/docs (OpenAPI)
```

### Quick API Smoke Tests (Local or Deployed URL)

```bash
export BASE_URL="http://127.0.0.1:8000"   # or your live Azure Container Apps HTTPS URL

# Health & active backend/spend check
curl -sS "$BASE_URL/health"

# S1: Submit a production access-policy change (pauses at durable Human Approval Gate)
curl -sS -X POST "$BASE_URL/api/v1/workflows/changes" \
  -H "Content-Type: application/json" \
  -d '{
    "idempotency_key": "demo-prod-001",
    "title": "Tighten production door-unlock JWT signing window",
    "service": "access-policy",
    "environment": "production",
    "change_type": "access_policy",
    "description": "Reduce JWT acceptance window from 12h to 6h.",
    "requester": "demo@accesscore.example"
  }'

# S1: Approve the paused run (resumes from LangGraph checkpoint without re-calling LLM)
curl -sS -X POST "$BASE_URL/api/v1/workflows/changes/<RUN_ID>/decision" \
  -H "Content-Type: application/json" \
  -d '{"decision": "approve", "reviewer": "lead@accesscore.example", "comment": "Canary verified"}'

# S2: Investigate a synthetic incident (returns structured evidence, hypotheses, validation & telemetry)
curl -sS -X POST "$BASE_URL/api/v1/incidents/investigate" \
  -H "Content-Type: application/json" \
  -d '{
    "incident_id": "INC-2026-001",
    "title": "EU-West door unlock 504 timeouts after v2.14.0",
    "service": "door-controller-gateway",
    "severity": "sev1",
    "description": "18% HTTP 504 timeouts on mobile unlock requests after v2.14.0 deploy."
  }'

# Live LiteLLM usage & cost telemetry summary
curl -sS "$BASE_URL/api/v1/telemetry/summary"
```

---

## Running Evaluations

```bash
# Live 29-case Baseline vs. Optimized benchmark via LiteLLM (writes evals/results/summary.json)
uv run python -m evals.run_evals --mode live --profiles baseline optimized

# Fast offline deterministic eval check (zero API spend)
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
```

---

## Microsoft Azure Cloud Deployment (Zero Local Docker)

Container images are built in CI via GitHub Actions ([`.github/workflows/ci-and-image.yml`](.github/workflows/ci-and-image.yml)) after all 6 `./check` gates pass and published to GitHub Container Registry (`ghcr.io/yeeway69/assa-abloy-ai-enablement:latest`).

`infra/deploy-azure.sh` provisions a single resource group (`rg-accesscore-eval`) containing:
- **Azure Container Apps** (`ca-accesscore` in `swedencentral`, scale `0..3`, external HTTPS ingress, non-root container)
- **Azure Database for PostgreSQL Flexible Server** (`pg-accesscore-sp-1a84ae` in `spaincentral`, Burstable `Standard_B1ms`, 32 GB, TLS required) for durable LangGraph checkpoints & audit tables
- **Azure Key Vault** (`kv-accesscore-1a84ae`, RBAC-enabled) holding `anthropic-api-key` and `database-url`, bound via **System-Assigned Managed Identity** (`Key Vault Secrets User`)
- **Azure Log Analytics Workspace** (`law-accesscore-1a84ae`) for end-to-end execution trace logs

```bash
# Sign in once (use --use-device-code if browser callback is blocked)
az login --use-device-code

# Deploy end-to-end
bash infra/deploy-azure.sh

# Inspect live execution logs in Azure Container Apps / Log Analytics
az containerapp logs show --name ca-accesscore --resource-group rg-accesscore-eval --tail 50

# Clean 1-command teardown when finished ($0 ongoing cost)
bash infra/teardown-azure.sh
```

---

## Troubleshooting

- **`SpendCapExceededError` (HTTP 402):** Cumulative spend reached `SPEND_CAP_USD` (default `$15.00`). Increase `SPEND_CAP_USD` in `.env` or Azure Container App env vars only after reviewing `/api/v1/telemetry/summary`.
- **`UnsupportedParamsError` on Claude 5.5 models:** `src/accesscore/gateway.py` sets `litellm.drop_params = True` so models that disallow custom `temperature` drop unsupported parameters automatically.
- **Safari blocks `az login` localhost redirect or Entra Security Defaults blocks device code (`AADSTS530035`):** Run `BROWSER='/bin/echo %s' az login --tenant <TENANT_ID>` and paste the printed authorization URL into a **Chrome Incognito** window to complete MFA cleanly.
- **PostgreSQL connection refused during local testing:** Leave `DATABASE_URL=sqlite:///./data/accesscore.db` locally; PostgreSQL is only required when `DATABASE_URL` begins with `postgresql://`.
