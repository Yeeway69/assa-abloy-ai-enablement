# Security Note, Known Limitations & Production Readiness

[Overview](../README.md) · [Architecture](ARCHITECTURE.md) · [Evaluation & Cost](EVALUATION_AND_COST_REPORT.md) · **Security & Limitations** · [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io)

---

## 1. Security & Responsible AI Controls

| Control Area | Enforced Mechanism | Verification / Source |
|---|---|---|
| **Secrets Hygiene** | `.env` gitignored; zero hardcoded keys in repo | `./check` Gate 1 regex + tracked-file scan |
| **Cloud Secret Storage** | `ANTHROPIC_API_KEY` & `DATABASE_URL` in RBAC **Azure Key Vault** | `infra/deploy-azure.sh` (`keyvaultref` + System-Assigned Managed Identity, `Key Vault Secrets User`) |
| **Container Least Privilege** | Non-root `appuser` process in slim Python 3.12 container | `Dockerfile` (`USER appuser`) |
| **Data Handling** | 100% synthetic **AccessCore** domain; zero customer or production data | Repository & `evals/datasets/` |
| **Single Model Boundary** | All LLM calls isolated to `src/accesscore/gateway.py` via LiteLLM | `./check` Gate 2 Python AST check |
| **Fail-Closed Spend Cap** | Startup hydrates spend from DB; pre-call check raises HTTP `402` above `$15.00` | `api.py` + `gateway.py` + `tests/test_gateway.py` |
| **Reproducible Dependencies** | All packages hash-locked in `uv.lock` (`litellm==1.112.2`, `langgraph==1.2.25`, `langchain-core==1.9.1`) | `uv.lock` + `Dockerfile` (`uv sync --frozen --no-dev`) |
| **Safe Execution & Oversight** | S1 deterministic policy floor, separation of duties (`HTTP 403`), compensating rollback; S2 read-only tools, citation verifier, `auto_executed=False` | `change_intake.py`, `incident_investigator.py`, `tests/` |

### Deterministic Guardrails & Human Oversight
- **S1 (Change Workflow):** AI triage enriches metadata, while `evaluate_deterministic_policy()` owns prohibited-operation blocks (`DROP TABLE`, `disable auth`, `bypass approval`, `disable mfa`) and tier-0 production risk floors. Prompt-injection attempts (`S1-05`) cannot bypass the approval gate. High-risk changes pause at a durable LangGraph `interrupt()` checkpoint; requester self-approval is refused with `HTTP 403` (`SelfApprovalForbiddenError`), and post-canary verification failure, rejection, or expiry records a compensating `canary_rollback`.
- **S2 (Incident Investigator):** All four tools are strictly **read-only**. `enforce_groundedness_and_authority()` verifies every cited `evidence_id` against actual tool outputs, strips fabricated IDs, enforces `≥2` independent corroborating sources before asserting a root cause, forces abstention/escalation on missing or conflicting telemetry, escalates privileged security/physical-safety boundaries, and locks `auto_executed=False` + `requires_engineer_review=True` on all medium/high-impact recommendations.

---

## 2. Known Limitations (Current Assessment Scope)

1. **Open Demo Ingress:** The deployed Azure Container App endpoint has no SSO/OIDC login wall so assessors can test the live Control Plane and API directly without tenant provisioning.
2. **In-Process Background Tasks & Process-Local Cache:** S1 `async_mode=true` (`HTTP 202`) runs in FastAPI `BackgroundTasks`, and bounded rollout backoff sleeps in-node. Durable LangGraph `interrupt()` checkpoints and persisted `execution_logs` survive container restarts, and overdue approvals reconcile to `EXPIRED` on read across both `workflow_runs` and the LangGraph checkpointer; however, mid-flight `BackgroundTasks` crashes are not automatically replayed on startup, expiry sweeps are not scheduled out-of-band, and the LiteLLM response cache is process-local memory rather than Redis.
3. **Synthetic Rollout & Evidence Targets:** S1's canary runner and S2's four evidence tools operate over curated synthetic data rather than live Kubernetes, Datadog, GitHub, or PagerDuty connectors.
4. **PostgreSQL Public Service Perimeter:** Azure PostgreSQL Flexible Server uses Azure-services access (`0.0.0.0`) with mandatory TLS (`sslmode=require`) and keepalive connection pools rather than private VNet injection.
5. **Single Active Provider Key:** `config/models.yaml` supports any LiteLLM provider without code changes, while live runs use Anthropic Claude 5.5 models with Claude 4.6/4.5 fallbacks.

---

## 3. How the Solution Scales & Production Upgrades

| Area | Assessment Implementation | Production Upgrade |
|---|---|---|
| **AuthN / AuthZ** | Open HTTPS endpoint + app-level separation of duties (`requester != approver`, `HTTP 403`) | Microsoft Entra ID (OIDC) + RBAC (`requester`, `approver`, `sre_oncall`, `admin`) binding caller identity cryptographically so requester/reviewer identities cannot be spoofed |
| **Async Orchestration** | FastAPI `BackgroundTasks` + LangGraph `interrupt()` | External queue/worker tier (**Azure Service Bus** / **Durable Functions**) for multi-minute rollouts, crash replay, and scheduled expiry sweeps |
| **Network Isolation** | Public ingress + PostgreSQL `sslmode=require` | VNet-integrated Container Apps + PostgreSQL Private Endpoint + Key Vault Private Link + fixed egress allow-list |
| **LiteLLM & Caching** | Embedded `ModelGateway` + in-memory cache | Dedicated **LiteLLM Proxy** backed by **Azure Cache for Redis** (shared cache, distributed rate limits, per-team virtual keys & org spend ledger) |
| **Tool Connectors** | Synthetic read-only toolbox | Scoped read-only MCP / API connectors to Azure Monitor, GitHub, ArgoCD/AKS, and runbook stores with per-user OAuth propagation |
| **Observability & Alerts** | Logfmt stdout → Log Analytics + persisted `execution_logs` | OpenTelemetry traces exported to **Azure Application Insights** with alerts on retry exhaustion, 80% spend cap, fabricated-citation spikes, and expired approvals |
| **Checkpoint Retention** | Unbounded checkpoint history | Scheduled retention job pruning completed checkpoints >30 days while keeping immutable compliance audit logs in append-only storage |
