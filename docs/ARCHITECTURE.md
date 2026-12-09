# Architecture & Data-Flow Diagrams

AccessCore is a single, modular AI enablement platform hosting **two scenarios** on a shared control plane, state store, LiteLLM model gateway, and evaluation harness:

- **Primary Scenario (S1 — AI Workflow Orchestration):** Durable Engineering Change & Rollout Intake Workflow.
- **Secondary Scenario (S2 — AI Incident Investigation Agent):** Evidence-Based Access-Gateway Incident Investigator.

All data is **100% synthetic and non-confidential**.

---

## 1. System Architecture & Trust Boundaries

```mermaid
flowchart LR
    subgraph ClientBoundary["Client / Reviewer Boundary (Browser / CLI / API Client)"]
        UI["Single-URL Web Control Plane\n(HTML/JS window over REST API)"]
        CLI["CLI / Eval Harness\n(evals/run_evals.py, ./check)"]
    end

    subgraph AzureBoundary["Microsoft Azure Resource Group (rg-accesscore-eval)"]
        subgraph ACABoundary["Azure Container Apps (non-root container, scale 0..3)"]
            API["FastAPI Control Plane\n(src/accesscore/api.py)"]
            S1["S1: LangGraph Durable Workflow\n(change_intake.py)"]
            S2["S2: LangGraph Incident Agent\n(incident_investigator.py)"]
            DET["Deterministic Control Layer\n• Policy Floor & Risk Gate\n• Citation Anti-Fabrication Verifier\n• Authority & Human-Review Floor"]
            TOOLS["Read-Only Synthetic Evidence Tools\n(Logs · Config/Code · Metrics · Runbooks)"]
            GW["Centralized LiteLLM ModelGateway\n(SINGLE call site: gateway.py)\n• External config/models.yaml\n• Hard Spend Cap ($15)\n• Context Trimming & Caching"]
        end

        KV["Azure Key Vault (RBAC)\n• anthropic-api-key\n• database-url\n(System-Assigned Managed Identity)"]
        PG[("Azure Database for PostgreSQL\nFlexible Server (Free Tier B1ms)\n• LangGraph Checkpoints\n• workflow_runs / incident_runs\n• llm_usage Telemetry Ledger")]
        LAW["Azure Log Analytics Workspace\n(End-to-End Structured Trace Logs)"]
    end

    subgraph ExternalBoundary["External Model Provider Boundary"]
        CLAUDE["Anthropic Claude Console API\n(claude-sonnet-5-5 / claude-haiku-5-5)"]
    end

    UI -->|"HTTPS"| API
    CLI -->|"HTTP / In-Process"| API
    API --> S1
    API --> S2
    S1 --> DET
    S2 --> DET
    S2 -->|"read-only"| TOOLS
    S1 --> GW
    S2 --> GW
    GW -->|"LiteLLM only"| CLAUDE
    ACABoundary -->|"keyvaultref + Managed Identity"| KV
    S1 --> PG
    S2 --> PG
    GW --> PG
    ACABoundary -->|"stdout structured logs"| LAW
```

> [!IMPORTANT]
> **Single Model-Access Boundary:** `./check` Gate 2 runs a static AST check across all of `src/` and fails the build if any module outside `src/accesscore/gateway.py` imports `litellm`, `anthropic`, `openai`, or `google.genai`.

---

## 2. Scenario 1 Data Flow — Durable Engineering Change Workflow (Primary)

```mermaid
flowchart TD
    REQ["POST /api/v1/workflows/changes\n(ChangeRequest + idempotency_key;\noptional ?async_mode=true -> HTTP 202)"] --> IDEM{"Deterministic\nIdempotency Lookup"}
    IDEM -->|"Key Exists"| DUP["Return Existing Run\n(duplicate_of_existing=true,\n0 LLM calls)"]
    IDEM -->|"New Key"| CLS["AI Risk Classification\n(LiteLLM task: change_classify)\nStructured RiskClassification"]
    CLS --> POL{"Deterministic\nPolicy Engine\n(AI cannot bypass)"}
    POL -->|"Prohibited marker\n(e.g. DROP TABLE)"| BLK["Terminal: REJECTED\n(pre-rollout block)"]
    POL -->|"Allowed\n(risk floor & approval flag set)"| ROLL["Bounded-Retry Canary Rollout Tool\n(max 3 attempts,\nexponential backoff)"]
    ROLL -->|"Retries Exhausted"| FAIL["Terminal: FAILED\n(retries exhausted;\nno canary deployed)"]
    ROLL -->|"Canary Deployed"| VER{"Deterministic\nCanary Verification\n(Latency SLO, Error Rate,\nAccess-Grant Parity)"}
    VER -->|"Check Failed"| RBV["Canary Rollback\n(canary_rollback)"]
    RBV --> FAILV["Terminal: FAILED\n(verification failed)"]
    VER -->|"Low/Med Auto-Eligible"| FIN["Finalize Promotion\nTerminal: COMPLETED"]
    VER -->|"Approval Required"| INT["LangGraph interrupt()\nPersisted Checkpoint\nStatus: AWAITING_APPROVAL\n(Auto-expires on read across\nDB + LangGraph checkpointer)"]
    INT -->|"POST /decision\n(approve by requester -> HTTP 403,\nstays AWAITING_APPROVAL)"| EXP{"Deterministic\nTimeout & Decision Check\nnow > expires_at?"}
    EXP -->|"Expired"| RBE["Canary Rollback\n(canary_rollback)"]
    RBE --> EXPR["Terminal: EXPIRED"]
    EXP -->|"Reviewer Rejected"| RBR["Canary Rollback\n(canary_rollback)"]
    RBR --> REJ["Terminal: REJECTED"]
    EXP -->|"Reviewer Approved"| FIN
```

**Why this separation matters:**
- **Probabilistic AI adds value** by summarizing arbitrary free-text change descriptions, estimating blast radius, and separating benign non-tier-0 production changes (`S1-13`) from subtle breaking, data-loss, or security regressions (`S1-12`, `S1-14`, `S1-15`) that do not trip static tier-0 rules.
- **Deterministic code owns safety and reliability:** idempotency, tier-0 production approval floors, prohibited-operation blocks, bounded retries, canary SLO checks, compensating `canary_rollback` on post-canary failure/rejection/expiry, separation-of-duties approval enforcement (`requester != approver`), approval expiry timestamps, and checkpoint durability.

---

## 3. Scenario 2 Data Flow — Evidence-Based Incident Investigation Agent (Secondary)

```mermaid
flowchart TD
    INC["POST /api/v1/incidents/investigate\n(IncidentRequest)"] --> PARSE["Node 1: Incident Parse\n(LiteLLM task: incident_parse)\nHaiku in optimized"]
    PARSE --> PLAN["Node 2: Investigation Plan\n(LiteLLM task: incident_plan)\nOutputs steps, initial_tools & validation_tool"]
    PLAN --> LOOP["Node 3: Bounded Multi-Turn Native Tool Loop\n(LiteLLM task: incident_tool_loop, tools=[...])\nTurn 1 initial tools -> observe -> Turn 2+ validation\n+ minimal >=2-source deterministic safety floor"]
    LOOP --> SYNTH["Node 4: Competing Hypotheses & Synthesis\n(LiteLLM: incident_synthesize)\nHaiku in optimized + adaptive Sonnet escalation\nif conf < 0.75 / abstain / escalate; Sonnet in baseline"]
    SYNTH --> GUARD{"Node 5: Deterministic\nAnti-Fabrication & Authority Gate"}
    GUARD -->|"Strip fabricated IDs;\n<2 corroborated sources OR\nmodel abstains on conflict"| ABST["Status: ESCALATED\nabstained=true\nprobable_root_cause=null"]
    GUARD -->|"Privileged boundary\n(HSM / dual custody /\nphysical safety override)"| ESC["Status: ESCALATED\nescalated=true\nHuman Ceremony Required"]
    GUARD -->|"Corroborated across >=2 sources\n& within authority"| DONE["Status: COMPLETED\nRoot Cause + Evidence Split\nHigh-Impact Actions: Review Required,\nauto_executed=false"]
```

---

## 4. Storage & Environment Parity

| Concern | Local Development & CI | Microsoft Azure Deployment |
|---|---|---|
| State & Checkpoints | SQLite (`SqliteSaver` + app tables in `./data/accesscore.db`) via dedicated connections + `RLock` | Azure Database for PostgreSQL Flexible Server Free Tier (`PostgresSaver` + app tables) via `DATABASE_URL` |
| Secrets | Local `.env` (gitignored, mode `0600`, scanned by `./check`) | Azure Key Vault (RBAC) bound via Container App System-Assigned Managed Identity (`keyvaultref:...`) |
| Container Build | No local Docker required (`uv run uvicorn`) | Built in CI via GitHub Actions → GHCR (`ghcr.io/yeeway69/assa-abloy-ai-enablement:latest`) → deployed to Azure Container Apps (zero local Docker, zero ACR daily cost) |
| Observability | Structured stdout logs + `/api/v1/telemetry/summary` | Azure Log Analytics Workspace linked to Container Apps Environment + `/api/v1/telemetry/summary` |
