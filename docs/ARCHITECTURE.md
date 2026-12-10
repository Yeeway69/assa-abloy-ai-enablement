# Architecture & Data-Flow Diagrams

[Overview](../README.md) · **Architecture** · [Evaluation & Cost](EVALUATION_AND_COST_REPORT.md) · [Security & Limitations](SECURITY_AND_LIMITATIONS.md) · [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io)

AccessCore hosts **two scenarios** on one modular platform (100% synthetic, non-confidential data):
- **Primary (S1 — AI Workflow Orchestration):** Durable Engineering Change & Rollout Intake Workflow.
- **Secondary (S2 — AI Incident Investigation Agent):** Evidence-Based Access-Gateway Incident Investigator.

---

## 1. System Architecture & Trust Boundaries

```mermaid
flowchart TB
    subgraph Client["Client Boundary"]
        direction LR
        UI["Web Control Plane\n(Browser UI)"]
        CLI["CLI & Eval Harness\n(run_evals.py · ./check)"]
    end

    subgraph Azure["Microsoft Azure Resource Group (rg-accesscore-eval)"]
        subgraph ACA["Azure Container Apps (non-root · scale 1..3)"]
            API["FastAPI Control Plane\n(api.py)"]
            S1["S1: LangGraph Workflow\n(change_intake.py)"]
            S2["S2: Incident Agent\n(incident_investigator.py)"]
            DET["Deterministic Control Layer\nPolicy Floor · Anti-Fabrication · Authority"]
            TOOLS["Read-Only Evidence Tools\nLogs · Config · Metrics · Runbooks"]
            GW["LiteLLM ModelGateway\nSINGLE Call Site · config/models.yaml\nSpend Cap ($15) · Cache · Trim"]
        end

        subgraph Platform["Azure Managed Services"]
            direction LR
            KV["Azure Key Vault\nManaged Identity RBAC"]
            PG[("Azure PostgreSQL\nCheckpoints · Runs\nUsage · Exec Logs")]
            LAW["Log Analytics\nStructured Trace Logs"]
        end
    end

    subgraph External["External Model Provider Boundary"]
        CLAUDE["Anthropic Claude Console\nSonnet 5.5 / Haiku 5.5"]
    end

    UI -->|"HTTPS"| API
    CLI -->|"HTTP / In-Process"| API
    API --> S1 & S2
    S1 --> DET
    S2 --> DET
    S2 -->|"read-only"| TOOLS
    S1 & S2 --> GW
    GW -->|"LiteLLM only"| CLAUDE
    ACA -->|"keyvaultref"| KV
    S1 & S2 & GW -->|"ConnectionPool"| PG
    ACA -->|"stdout logfmt"| LAW
```

> [!IMPORTANT]
> **Single Model-Access Boundary:** `./check` Gate 2 runs a static Python AST check across `src/` and fails if any module outside `src/accesscore/gateway.py` imports `litellm`, `anthropic`, `openai`, or `google.genai`.

---

## 2. Scenario 1 Data Flow — Durable Engineering Change Workflow (Primary)

```mermaid
flowchart TD
    REQ["POST /api/v1/workflows/changes\n(optional async_mode=true -> HTTP 202)"] --> IDEM{"Idempotency\nLookup"}
    IDEM -->|"Key Exists"| DUP["Return Existing Run\n(0 LLM calls)"]
    IDEM -->|"New Key"| CLS["AI Risk Triage\n(LiteLLM: change_classify)"]
    CLS --> POL{"Deterministic\nPolicy Engine"}
    POL -->|"Prohibited Marker"| BLK["REJECTED\n(pre-rollout block)"]
    POL -->|"Allowed"| ROLL["Canary Rollout\n(max 3 retries · backoff)"]
    ROLL -->|"Retries Exhausted"| FAIL["FAILED\n(no canary deployed)"]
    ROLL -->|"Canary Deployed"| VER{"Canary SLO\nVerification"}
    VER -->|"Check Failed"| RBV["canary_rollback"] --> FAILV["FAILED\n(rolled back)"]
    VER -->|"Auto-Eligible"| FIN["final_promotion\nCOMPLETED"]
    VER -->|"Approval Required"| INT["LangGraph interrupt()\nAWAITING_APPROVAL"]
    INT -->|"POST /decision\n(self-approve -> HTTP 403)"| EXP{"Timeout &\nDecision Check"}
    EXP -->|"Expired (or on read)"| RBE["canary_rollback"] --> EXPR["EXPIRED"]
    EXP -->|"Rejected"| RBR["canary_rollback"] --> REJ["REJECTED"]
    EXP -->|"Approved"| FIN
```

**Probabilistic vs. Deterministic Split:**
- **Probabilistic AI** summarizes arbitrary free-text requests, estimates blast radius, and flags non-tier-0 production regressions (`S1-12`, `S1-14`, `S1-15`) while letting benign additive changes auto-complete (`S1-13`).
- **Deterministic code** owns idempotency, prohibited-operation blocks, tier-0 production risk floors, bounded retries, canary SLO checks, compensating `canary_rollback`, separation of duties (`requester != approver`, `HTTP 403`), approval expiry (synced across app state and LangGraph checkpointer), and restart-safe checkpoints.

---

## 3. Scenario 2 Data Flow — Evidence-Based Incident Investigator (Secondary)

```mermaid
flowchart TD
    INC["POST /api/v1/incidents/investigate"] --> PARSE["1. Parse Incident\n(incident_parse)"]
    PARSE --> PLAN["2. Build Plan\n(incident_plan)"]
    PLAN --> LOOP["3. Native Tool Loop (max 4 turns)\n4 Read-Only Sources + >=2-Source Floor"]
    LOOP --> SYNTH["4. Competing Hypotheses\n(Haiku + Adaptive Sonnet if conf < 0.75\nor abstain / escalate)"]
    SYNTH --> GUARD{"5. Deterministic\nCitation & Authority Gate"}
    GUARD -->|"Fabricated IDs stripped or\n<2 corroborated sources / conflict"| ABST["ESCALATED\nabstained=true\nroot_cause=null"]
    GUARD -->|"Privileged Boundary\n(HSM / Safety Override)"| ESC["ESCALATED\nescalated=true\nHuman Ceremony"]
    GUARD -->|"Corroborated >=2 Sources\n& Within Authority"| DONE["COMPLETED\nObserved vs. Inferred\nauto_executed=false"]
```

---

## 4. Storage, Runtime & Environment Parity

| Concern | Local Development & CI | Microsoft Azure Deployment |
|---|---|---|
| **State & Checkpoints** | SQLite (`SqliteSaver` + app tables in `./data/accesscore.db`, dedicated connections + `RLock`) | Azure PostgreSQL Flexible Server (`PostgresSaver` + app tables via separate keepalive `ConnectionPool`s) |
| **Secrets & Identity** | Local `.env` (gitignored, scanned by `./check` Gate 1) | Azure Key Vault (RBAC) bound via System-Assigned Managed Identity (`Key Vault Secrets User`) |
| **Container & Scaling** | Local `uv run uvicorn` (no Docker needed) | GitHub Actions → GHCR → Azure Container Apps (`min-replicas 1..3`, non-root `appuser`) |
| **Observability** | Structured logfmt stdout + `GET /api/v1/logs?run_id=...` + Control Plane drawer | Azure Log Analytics Workspace (stdout logfmt) + persisted `execution_logs` + `/api/v1/telemetry/summary` |
