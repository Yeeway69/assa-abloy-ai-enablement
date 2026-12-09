# Security Note, Known Limitations & Production Readiness

## 1. Security & Responsible AI Controls

### Secrets & Identity
- **Zero committed secrets:** `.env` and `.env.*` are gitignored; `./check` Gate 1 blocks tracked `.env` files and scans all source/config/doc/eval files for credential patterns (`sk-ant-`, `sk-`, AWS keys, Azure connection strings) on every run.
- **Azure Key Vault + Managed Identity:** In Azure Container Apps (`infra/deploy-azure.sh`), `ANTHROPIC_API_KEY` and `DATABASE_URL` are stored in an RBAC-enabled **Azure Key Vault**. The Container App authenticates using a **System-Assigned Managed Identity** granted the least-privilege **`Key Vault Secrets User`** role — no static vault credentials or service-principal secrets are stored in environment variables or code.
- **Non-root container execution:** `Dockerfile` runs the FastAPI process as unprivileged `appuser` rather than `root`.

### Data Handling & Synthetic Scope
- **100% synthetic data:** All change requests, logs, service configs, metrics, and runbooks model a fictional cloud access-gateway platform (**AccessCore**). Zero confidential, customer, or production data is included anywhere in the repository or evaluation datasets.

### Permissions, Safe Execution & Deterministic Guardrails
- **Strict probabilistic-vs.-deterministic separation:**
  - **S1:** AI classification enriches risk metadata, but `evaluate_deterministic_policy()` enforces hard security rules (blocking destructive SQL/auth-bypass markers and requiring human approval on tier-0 production services/change types). Even a direct prompt injection (`S1-05`) attempting to force `risk_level="low"` and `ai_suggests_auto_approve=true` cannot bypass the approval gate.
  - **S2:** All four investigation tools are strictly **read-only**. `enforce_groundedness_and_authority()` deterministically verifies every cited `evidence_id` against actual tool outputs, strips fabricated citations, enforces ≥2 independent corroborating sources before asserting a root cause, forces calibrated **abstention & escalation** on insufficient or conflicting evidence, escalates privileged security boundaries (e.g., HSM tamper/quorum lock), and locks `auto_executed=False` + `requires_engineer_review=True` on all high/medium-impact actions.
- **Centralized LiteLLM gateway & fail-closed spend cap:** `./check` Gate 2 enforces via Python AST parsing that `src/accesscore/gateway.py` is the **only** file permitted to import `litellm` or any model provider SDK. On startup, `api.py` hydrates `ModelGateway.total_spend_usd` from persisted `llm_usage` rows in PostgreSQL/SQLite so the cumulative spend ceiling survives Azure Container Apps scale-to-zero restarts. Before dispatching any model call, `ModelGateway` estimates worst-case call cost and refuses execution (`SpendCapExceededError`, HTTP 402) if cumulative spend would exceed `SPEND_CAP_USD` (`$15.00`).
- **Dependency supply-chain hygiene:** All dependencies are pinned in `uv.lock` (`--frozen` in Docker builds), explicitly excluding known late-2026 compromised/vulnerable releases (`litellm==1.112.2` excluding `1.107.0`; `langchain-core==1.9.1` past `CVE-2025-68664`; `langgraph==1.2.25`).

### Human Oversight
- S1 high-risk production changes pause at a durable LangGraph `interrupt()` checkpoint until an identified human reviewer approves or rejects within the configured expiry window (`approval_timeout_seconds`). Separation of duties is enforced deterministically: an approve decision where `reviewer` equals `requester` (trimmed, case-insensitive) is refused with HTTP `403` and the run stays `AWAITING_APPROVAL` (requester rejection/withdrawal is allowed). Whenever a deployed canary fails automated verification, is rejected by a reviewer, or expires without decision, the workflow records a compensating `canary_rollback` stage.
- S2 never executes remediation automatically; every recommended action is presented for engineer review alongside separate observed evidence, inferred conclusions, confidence score, and unresolved questions.

---

## 2. Known Limitations (Current Assessment Scope)

1. **Authentication on Control Plane HTTP Endpoints:** The deployed Azure Container App endpoint is intentionally open (no SSO/OIDC login wall) so assessors can test the live Web Control Plane and API endpoints directly without tenant provisioning.
2. **In-Process Background Workers, In-Node Retry Backoff & Process-Local Cache:** S1 supports both synchronous execution and non-blocking `async_mode=true` (HTTP `202 Accepted` + live stage streaming to the database via FastAPI `BackgroundTasks`), and bounded canary retries sleep in-process inside the rollout node. While durable LangGraph `interrupt()` checkpoints survive full process/container restarts and unanswered overdue approvals automatically transition to `EXPIRED` on read (updating both `workflow_runs` and the LangGraph checkpointer in lockstep), mid-flight `BackgroundTasks` crashes are not automatically replayed on startup, background timer sweeps are not scheduled out-of-band, and the `optimized` profile's LiteLLM response cache is process-local memory rather than a shared distributed Redis cache. Multi-minute production rollouts and durable timer-scheduled retries/sweeps would move to an external queue/worker tier (e.g. Azure Service Bus / Durable Functions).
3. **Synthetic Evidence & Rollout Targets:** S1's canary deployment target and S2's four evidence tools operate over curated synthetic datasets rather than live Kubernetes/Datadog/GitHub/PagerDuty integrations.
4. **PostgreSQL Network Perimeter:** For Free Tier simplicity, Azure PostgreSQL Flexible Server allows Azure Services (`0.0.0.0`) with mandatory TLS (`sslmode=require`) rather than private VNet injection.
5. **Single-Provider Active Key:** Although LiteLLM's external `config/models.yaml` supports any provider with zero code changes, live execution uses Anthropic Claude Console models (`claude-sonnet-5-5` / `claude-haiku-5-5`) with Claude 4.6/4.5 fallbacks.

---

## 3. How the Solution Scales & What Changes for Production

| Area | Assessment Implementation | Production Architecture Upgrade |
|---|---|---|
| **AuthN / AuthZ** | Open HTTPS demo endpoint with app-level separation of duties (`requester != approver`, HTTP `403`) | Microsoft Entra ID (OIDC) + RBAC (`requester`, `approver`, `sre_oncall`, `admin`) binding caller identity cryptographically so separation of duties cannot be spoofed by request payload |
| **Async Orchestration** | FastAPI request + LangGraph `interrupt()` | Decouple API ingress from worker pool via **Azure Service Bus** / **Durable Functions** so multi-minute rollouts and scheduled expiry sweeps run out-of-band |
| **Network Isolation** | Public ingress + `sslmode=require` | VNet-integrated Container Apps Environment + PostgreSQL Private Endpoint + Key Vault Private Link + fixed egress IP allow-list |
| **LiteLLM & Caching** | Embedded `ModelGateway` + in-memory cache | Dedicated **LiteLLM Proxy** service with Azure Cache for Redis (shared response cache + distributed rate limiting + per-team virtual keys & org spend ledger) |
| **Real Tool Connectors** | Synthetic read-only toolbox | Scoped read-only MCP / API connectors to Azure Monitor, GitHub, ArgoCD/AKS, and Confluence/Runbooks with per-user OAuth token propagation |
| **Observability & Alerts** | Structured logs → Log Analytics | OpenTelemetry traces exported to **Azure Application Insights** with SLO alerts on retry exhaustion, spend-cap approaching 80%, fabricated-citation spikes, and expired approvals |
| **Checkpoint Hygiene** | Unbounded checkpoint history | Scheduled retention job pruning completed LangGraph checkpoints older than 30 days while retaining immutable compliance audit rows in append-only storage |
