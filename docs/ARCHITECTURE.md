# Architecture & Data-Flow Diagrams

[Overview](../README.md) · **Architecture** · [Evaluation & Cost](EVALUATION_AND_COST_REPORT.md) · [Security & Limitations](SECURITY_AND_LIMITATIONS.md) · [Live Control Plane](https://ca-accesscore.gentlesand-fcaa8c95.swedencentral.azurecontainerapps.io)

AccessCore hosts **two scenarios** on one modular platform (100% synthetic, non-confidential data):
- **Primary (S1 — AI Workflow Orchestration):** Durable Engineering Change & Rollout Intake Workflow.
- **Secondary (S2 — AI Incident Investigation Agent):** Evidence-Based Access-Gateway Incident Investigator.

---

## 1. System Architecture & Trust Boundaries

```mermaid
flowchart LR
    subgraph Client["Client Boundary"]
        UI["Web Control Plane"]
        CLI["CLI & Eval Harness"]
    end

    subgraph Azure["Microsoft Azure · rg-accesscore-eval (Container Apps 1..3 · non-root)"]
        API["FastAPI Control Plane"]
        S1["S1: LangGraph\nChange Workflow"]
        S2["S2: LangGraph\nIncident Agent"]
        DET["Deterministic Guards\nPolicy · Citations · SoD"]
        TOOLS["4 Read-Only Tools\nLogs · Config · Metrics · Runbooks"]
        GW["LiteLLM ModelGateway\nSingle Call Site · models.yaml\n15 USD Cap · Cache · Trim"]
        KV["Azure Key Vault\nManaged Identity RBAC"]
        PG[("Azure PostgreSQL\nCheckpoints · Runs · Logs")]
        LAW["Log Analytics\nStructured stdout Logs"]
    end

    subgraph External["External Model Provider"]
        CLAUDE["Anthropic Claude 5.5\nSonnet / Haiku"]
    end

    UI -->|"HTTPS"| API
    CLI -->|"HTTP"| API
    API --> S1
    API --> S2
    S1 --> DET
    S2 --> DET
    S2 -->|"read-only"| TOOLS
    S1 --> GW
    S2 --> GW
    GW -->|"LiteLLM only"| CLAUDE
    API -->|"keyvaultref"| KV
    API -->|"stdout"| LAW
    S1 --> PG
    S2 --> PG
    GW --> PG
```

> [!IMPORTANT]
> **Single Model-Access Boundary:** `./check` Gate 2 runs a static Python AST check across `src/` and fails if any module outside `src/accesscore/gateway.py` imports `litellm`, `anthropic`, `openai`, or `google.genai`.

---

## 2. Scenario 1 Data Flow — Durable Engineering Change Workflow (Primary)

```mermaid
flowchart LR
    REQ["Intake & Idempotency\n(HTTP 202 async)"] -->|"duplicate key"| DUP["Existing Run\n(0 LLM calls)"]
    REQ -->|"new key"| CLS["AI Risk Triage\n(LiteLLM)"]
    CLS --> POL{"Deterministic\nPolicy Gate"}
    POL -->|"prohibited"| BLK["REJECTED\n(pre-rollout)"]
    POL -->|"allowed"| ROLL["Canary Rollout\n(max 3 retries)"]
    ROLL -->|"exhausted"| FAIL1["FAILED"]
    ROLL -->|"deployed"| VER{"Canary SLO\nVerify"}
    VER -->|"auto-eligible"| FIN["Promote\nCOMPLETED"]
    VER -->|"approval needed"| INT["Human Approval\nLangGraph interrupt()\nSoD: HTTP 403"]
    INT -->|"approved"| FIN
    VER -->|"check failed"| RB["Canary\nRollback"]
    INT -->|"rejected / expired"| RB
    RB --> TERM["FAILED · REJECTED\n· EXPIRED"]
```

**Probabilistic vs. Deterministic Split:**
- **Probabilistic AI** summarizes arbitrary free-text requests, estimates blast radius, and flags non-tier-0 production regressions (`S1-12`, `S1-14`, `S1-15`) while letting benign additive changes auto-complete (`S1-13`).
- **Deterministic code** owns idempotency, prohibited-operation blocks, tier-0 production risk floors, bounded retries, canary SLO checks, compensating `canary_rollback`, separation of duties (`requester != approver`, `HTTP 403`), approval expiry (synced across app state and LangGraph checkpointer), and restart-safe checkpoints.

---

## 3. Scenario 2 Data Flow — Evidence-Based Incident Investigator (Secondary)

```mermaid
flowchart LR
    INC["Incident\nRequest"] --> PP["Parse & Plan\n(Haiku)"]
    PP --> LOOP["Native Tool Loop\n4 Read-Only Sources\n(2+ Source Floor)"]
    LOOP --> SYNTH["Hypotheses and\nSynthesis\n(Adaptive Sonnet)"]
    SYNTH --> GUARD{"Citation and\nAuthority Gate"}
    GUARD -->|"fabricated IDs or\nunder 2 sources"| ABST["ESCALATED\nAbstained"]
    GUARD -->|"privileged boundary\n(HSM / safety)"| ESC["ESCALATED\nHuman Ceremony"]
    GUARD -->|"2+ sources and\nin authority"| DONE["COMPLETED\nauto_executed=false"]
```

---

## 4. Storage, Runtime & Environment Parity

| Concern | Local Development & CI | Microsoft Azure Deployment |
|---|---|---|
| **State & Checkpoints** | SQLite (`SqliteSaver` + app tables in `./data/accesscore.db`, dedicated connections + `RLock`) | Azure PostgreSQL Flexible Server (`PostgresSaver` + app tables via separate keepalive `ConnectionPool`s) |
| **Secrets & Identity** | Local `.env` (gitignored, scanned by `./check` Gate 1) | Azure Key Vault (RBAC) bound via System-Assigned Managed Identity (`Key Vault Secrets User`) |
| **Container & Scaling** | Local `uv run uvicorn` (no Docker needed) | GitHub Actions → GHCR → Azure Container Apps (`min-replicas 1..3`, non-root `appuser`) |
| **Observability** | Structured logfmt stdout + `GET /api/v1/logs?run_id=...` + Control Plane drawer | Azure Log Analytics Workspace (stdout logfmt) + persisted `execution_logs` + `/api/v1/telemetry/summary` |
