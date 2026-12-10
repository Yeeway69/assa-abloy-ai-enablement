# AccessCore — AI Enablement Platform

**Overview** · [Architecture](docs/ARCHITECTURE.md) · [Evaluation & Cost](docs/EVALUATION_AND_COST_REPORT.md) · [Security & Limitations](docs/SECURITY_AND_LIMITATIONS.md) · [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io)

Hands-on technical assessment for **ASSA ABLOY — AI Enablement Engineer**. All workflows, incidents, logs, configs, metrics, and runbooks belong to **AccessCore**, a **100% synthetic, non-confidential** cloud access-gateway platform.

- **Web Control Plane:** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io
- **Health & Provenance:** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io/health
- **Interactive OpenAPI:** https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io/docs
- **Source Repository:** https://github.com/Yeeway69/assa-abloy-ai-enablement

---

## Selected Scenarios & Depth Split

| Role | Scenario | Core Capabilities |
|---|---|---|
| **Primary (Full Depth)** | **S1 — AI Workflow Orchestration** | Durable **LangGraph** change-intake workflow (`SQLite` locally / `PostgreSQL` on Azure); idempotency guard; LiteLLM risk triage; deterministic policy floor; async `HTTP 202` streaming; bounded retries & `FAILED` state; canary verification + compensating rollback; durable `interrupt()` human approval with separation of duties (`HTTP 403`), expiry, rejection, and restart resume. |
| **Secondary (Focused End-to-End)** | **S2 — AI Incident Investigation Agent** | Bounded multi-turn **native LiteLLM `tool_calls`** across 4 read-only synthetic sources (logs, config/code, metrics, runbooks); explicit plan & cross-source validation (`≥2` sources); competing hypotheses; code-enforced citation anti-fabrication verifier; calibrated abstention & escalation; human-reviewed remediation (`auto_executed=false`). |

Shared platform: one **FastAPI Control Plane**, one **centralized LiteLLM `ModelGateway`**, one **dual-backend `StateStore`**, end-to-end **structured trace logs** (stdout + `/api/v1/logs`), and one **reproducible evaluation harness**.

---

## Evaluation & Cost Snapshot (Live Claude 5.5 via LiteLLM)

Committed live results from [`evals/results/summary.json`](evals/results/summary.json) (29-case run on `2026-12-08`, commit `66cf7bb`; dataset expanded to **31 cases** [`17` S1 + `14` S2] adding canary-regression rollback `S1-16` and separation-of-duties `S1-17`, verified 31/31 offline, pending live benchmark run):

| Metric | Baseline (`sonnet` all) | Optimized (`haiku` + adaptive `sonnet`) | Delta |
|---|---:|---:|---:|
| **S1 Workflow Pass Rate** | 100.0% *(15/15 live)* | **100.0%** *(15/15 live)* | Preserved (≥85% gate) |
| **S2 Incident Pass Rate** | 100.0% *(10/10 dev, 4/4 ext)* | **100.0%** *(10/10 dev, 4/4 ext)* | Preserved (≥85% gate) |
| **S2 Evidence Precision / Fabricated IDs** | 100.0% / 0.0% | **100.0% / 0.0%** | Zero hallucinations |
| **Combined Evaluation Cost (USD)** | `$0.611020` | **`$0.115095`** | **-81.2% cost** |
| **Average Cost per Case (USD)** | `$0.021070` | **`$0.003969`** | **5.3× cheaper** |

Full failure analysis (6 empirically caught failures & fixes) and per-model usage breakdown: [`docs/EVALUATION_AND_COST_REPORT.md`](docs/EVALUATION_AND_COST_REPORT.md).

---

## Required Deliverables Map

| # | Required Deliverable | Location |
|---|---|---|
| 1 | **Source repository** | [`src/accesscore/`](src/accesscore/), [`tests/`](tests/), [`evals/`](evals/), [`config/models.yaml`](config/models.yaml) |
| 2 | **README** | [`README.md`](README.md) (this file) |
| 3 | **Architecture & data-flow diagrams** | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) |
| 4 | **Two working scenarios (S1 + S2)** | [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io) · [`change_intake.py`](src/accesscore/workflows/change_intake.py) · [`incident_investigator.py`](src/accesscore/agents/incident_investigator.py) |
| 5 | **Evaluation report** | [`docs/EVALUATION_AND_COST_REPORT.md`](docs/EVALUATION_AND_COST_REPORT.md) · [`evals/results/summary.json`](evals/results/summary.json) |
| 6 | **LiteLLM cost report** | [`docs/EVALUATION_AND_COST_REPORT.md`](docs/EVALUATION_AND_COST_REPORT.md#5-litellm-usage--cost-optimization-evidence) · Tab 3 (`LiteLLM Cost & Evals`) |
| 7 | **Security note** | [`docs/SECURITY_AND_LIMITATIONS.md`](docs/SECURITY_AND_LIMITATIONS.md#1-security--responsible-ai-controls) |
| 8 | **Known limitations & production scaling** | [`docs/SECURITY_AND_LIMITATIONS.md`](docs/SECURITY_AND_LIMITATIONS.md#2-known-limitations-current-assessment-scope) |

---

## Prerequisites

- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/) (local execution & tests)
- **Anthropic Claude Console API key** (`ANTHROPIC_API_KEY`, routed exclusively through LiteLLM)
- **Azure CLI (`az`) with `containerapp` extension** (cloud deployment only — images build in GitHub Actions and publish to GHCR)

---

## Local Setup & Running

```bash
# 1. Install pinned dependencies
uv sync --python 3.12

# 2. Configure local environment (never commit .env)
cp .env.example .env
# Edit .env and set ANTHROPIC_API_KEY=<your-key>

# 3. Run all 6 verification gates (secrets, LiteLLM AST boundary, config, ruff, pytest, eval datasets)
./check

# 4. Launch FastAPI + single-URL Web Control Plane
uv run uvicorn accesscore.api:app --host 127.0.0.1 --port 8000 --reload
# Open http://127.0.0.1:8000 (Control Plane) or http://127.0.0.1:8000/docs (OpenAPI)
```

### Quick API Smoke Tests (Local or Deployed URL)

```bash
export BASE_URL="http://127.0.0.1:8000"   # or your live Azure Container Apps HTTPS URL

# Health, active backend, spend & build provenance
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

# S1: Approve the paused run (resumes from LangGraph checkpoint with 0 extra LLM calls)
curl -sS -X POST "$BASE_URL/api/v1/workflows/changes/<RUN_ID>/decision" \
  -H "Content-Type: application/json" \
  -d '{"decision": "approve", "reviewer": "lead@accesscore.example", "comment": "Canary verified"}'

# S2: Investigate a synthetic incident
curl -sS -X POST "$BASE_URL/api/v1/incidents/investigate" \
  -H "Content-Type: application/json" \
  -d '{
    "incident_id": "INC-2026-001",
    "title": "EU-West door unlock 504 timeouts after v2.14.0",
    "service": "door-controller-gateway",
    "severity": "sev1",
    "description": "18% HTTP 504 timeouts on mobile unlock requests after v2.14.0 deploy."
  }'

# Inspect complete start-to-finish structured logs for any run
curl -sS "$BASE_URL/api/v1/logs?run_id=<RUN_ID>"

# Live LiteLLM usage & cost telemetry summary
curl -sS "$BASE_URL/api/v1/telemetry/summary"
```

---

## Running Evaluations

```bash
# Live Baseline vs. Optimized benchmark via LiteLLM (writes evals/results/summary.json)
uv run python -m evals.run_evals --mode live --profiles baseline optimized

# Fast offline deterministic eval check (zero API spend)
uv run python -m evals.run_evals --mode offline --profiles baseline optimized
```

---

## Microsoft Azure Cloud Deployment

Container images are built in CI ([`.github/workflows/ci-and-image.yml`](.github/workflows/ci-and-image.yml)) after all 6 `./check` gates pass and published to GHCR (`ghcr.io/yeeway69/assa-abloy-ai-enablement:latest`).

`infra/deploy-azure.sh` provisions a single resource group (`rg-accesscore-eval`):
- **Azure Container Apps** (`ca-accesscore` in `swedencentral`, `min-replicas 1..3` by default via `AZURE_MIN_REPLICAS` for zero cold start, external HTTPS ingress, non-root container)
- **Azure Database for PostgreSQL Flexible Server** (`Standard_B1ms`, 32 GB, TLS required, keepalive connection pools) for durable LangGraph checkpoints, runs, usage ledger, and persisted execution logs
- **Azure Key Vault** (RBAC-enabled) holding `anthropic-api-key` and `database-url`, bound via **System-Assigned Managed Identity** (`Key Vault Secrets User`)
- **Azure Log Analytics Workspace** ingesting structured stdout execution trace logs

```bash
# Sign in once
az login --use-device-code

# Deploy end-to-end
bash infra/deploy-azure.sh

# Follow one complete execution in Azure Container Apps stdout logs
az containerapp logs show --name ca-accesscore --resource-group rg-accesscore-eval --tail 100

# Clean 1-command teardown ($0 ongoing cost)
bash infra/teardown-azure.sh
```

---

## Troubleshooting

- **`SpendCapExceededError` (HTTP 402):** Cumulative spend reached `SPEND_CAP_USD` (default `$15.00`). Review `/api/v1/telemetry/summary` before raising `SPEND_CAP_USD`.
- **`UnsupportedParamsError` on Claude 5.5 models:** `src/accesscore/gateway.py` sets `litellm.drop_params = True` so unsupported parameters (such as custom `temperature`) are dropped cleanly.
- **`az login` blocked by browser callback or Entra Security Defaults (`AADSTS530035`):** Run `BROWSER='/bin/echo %s' az login --tenant <TENANT_ID>` and open the printed URL in Chrome Incognito.
- **Local PostgreSQL not installed:** Keep `DATABASE_URL=sqlite:///./data/accesscore.db` locally; PostgreSQL is selected only when `DATABASE_URL` starts with `postgresql://`.
