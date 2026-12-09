"""Pydantic v2 domain contracts shared across API, workflows, agents, and evals."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

RiskLevel = Literal["low", "medium", "high", "critical"]
Environment = Literal["dev", "staging", "production"]
ChangeType = Literal[
    "config_update",
    "access_policy",
    "firmware_rollout",
    "schema_migration",
    "api_change",
    "hotfix",
]
WorkflowStatus = Literal[
    "PENDING",
    "RUNNING",
    "AWAITING_APPROVAL",
    "COMPLETED",
    "REJECTED",
    "EXPIRED",
    "FAILED",
]


def utc_now() -> datetime:
    return datetime.now(UTC)


class LLMUsageRecord(BaseModel):
    """Per-call LiteLLM telemetry captured by ModelGateway."""

    call_id: str
    run_id: str | None = None
    scenario: str = "s1_workflow"
    task: str
    profile: str
    model_alias: str
    litellm_model: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: float = Field(ge=0.0)
    retries: int = Field(default=0, ge=0)
    cache_hit: bool = False
    estimated_cost_usd: float = Field(ge=0.0)
    timestamp: datetime = Field(default_factory=utc_now)


class ChangeRequest(BaseModel):
    """Inbound request for Scenario 1 (Engineering Change & Rollout Intake)."""

    idempotency_key: str = Field(min_length=3, max_length=128)
    title: str = Field(min_length=3, max_length=200)
    service: str = Field(min_length=2, max_length=100)
    environment: Environment
    change_type: ChangeType
    description: str = Field(min_length=5, max_length=4000)
    requester: str = Field(min_length=3, max_length=150)
    approval_timeout_seconds: int = Field(default=3600, ge=1, le=86400)
    simulate_transient_failures: int = Field(default=0, ge=0, le=5)
    simulate_canary_regression: bool = False


class RiskClassification(BaseModel):
    """Structured LLM output for change risk enrichment."""

    risk_level: RiskLevel
    blast_radius: str = Field(min_length=2, max_length=600)
    summary: str = Field(min_length=5, max_length=1200)
    recommended_checks: list[str] = Field(default_factory=list)
    ai_suggests_auto_approve: bool = False


class PolicyDecision(BaseModel):
    """Deterministic enterprise policy ruling (cannot be overridden by LLM output)."""

    effective_risk: RiskLevel
    requires_human_approval: bool
    blocked: bool = False
    ai_overridden: bool = False
    reasons: list[str] = Field(default_factory=list)


class StageEvent(BaseModel):
    """Audit trail entry for a workflow or investigation stage."""

    stage: str
    status: Literal["started", "completed", "retried", "waiting", "failed", "rejected", "expired"]
    detail: str
    timestamp: datetime = Field(default_factory=utc_now)
    instance: str | None = None


class HumanDecision(BaseModel):
    """Human reviewer action on a paused approval gate."""

    decision: Literal["approve", "reject"]
    reviewer: str = Field(min_length=2, max_length=150)
    comment: str = Field(default="", max_length=1000)


class WorkflowRun(BaseModel):
    """Complete persisted snapshot of one Scenario 1 workflow instance."""

    run_id: str
    idempotency_key: str
    status: WorkflowStatus
    request: ChangeRequest
    classification: RiskClassification | None = None
    policy_decision: PolicyDecision | None = None
    requires_human_approval: bool = False
    approval_expires_at: datetime | None = None
    reviewer: str | None = None
    review_comment: str | None = None
    rollout_attempts: int = 0
    rollout_output: dict[str, Any] | None = None
    verification_checks: list[dict[str, Any]] = Field(default_factory=list)
    stage_history: list[StageEvent] = Field(default_factory=list)
    llm_usage: list[LLMUsageRecord] = Field(default_factory=list)
    error_message: str | None = None
    duplicate_of_existing: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Scenario 2 (Secondary): AI Incident Investigation Agent Contracts
# ---------------------------------------------------------------------------
IncidentSeverity = Literal["sev1", "sev2", "sev3", "sev4"]
IncidentStatus = Literal["RUNNING", "COMPLETED", "ESCALATED", "FAILED"]


class IncidentRequest(BaseModel):
    """Inbound alert/incident payload for Scenario 2."""

    incident_id: str = Field(min_length=3, max_length=64)
    title: str = Field(min_length=3, max_length=200)
    service: str = Field(min_length=2, max_length=100)
    severity: IncidentSeverity = "sev2"
    description: str = Field(min_length=5, max_length=4000)


class IncidentSummary(BaseModel):
    """Structured parse of the incident preserving technical indicators."""

    summary: str
    affected_service: str
    error_indicators: list[str] = Field(default_factory=list)
    severity: IncidentSeverity = "sev2"


class PlannedToolCall(BaseModel):
    tool: Literal[
        "query_application_logs",
        "inspect_service_config_and_code",
        "query_telemetry_metrics",
        "search_runbooks_and_known_issues",
    ]
    service: str = ""
    query: str = ""


class InvestigationPlan(BaseModel):
    steps: list[str] = Field(default_factory=list)
    initial_tools: list[PlannedToolCall] = Field(default_factory=list)
    validation_tool: PlannedToolCall | None = None


class ToolAuditEntry(BaseModel):
    phase: Literal["initial_collection", "cross_source_validation"]
    tool: str
    service: str
    query: str
    hits_count: int
    evidence_ids: list[str] = Field(default_factory=list)
    invoked_by: Literal["llm_native_tool_call", "deterministic_coverage_floor"] = "llm_native_tool_call"
    timestamp: datetime = Field(default_factory=utc_now)


class Hypothesis(BaseModel):
    hypothesis_id: str
    description: str
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    status: Literal["supported", "refuted", "inconclusive"] = "inconclusive"


class RecommendedAction(BaseModel):
    action: str
    impact: Literal["low", "medium", "high"] = "medium"
    requires_engineer_review: bool = True
    auto_executed: bool = False


class IncidentReport(BaseModel):
    """Complete structured Scenario 2 report with explicit evidence vs. inference split."""

    run_id: str
    incident_id: str
    status: IncidentStatus
    request: IncidentRequest
    parsed_summary: IncidentSummary | None = None
    plan: InvestigationPlan | None = None
    sources_inspected: list[str] = Field(default_factory=list)
    observed_evidence: list[dict[str, Any]] = Field(default_factory=list)
    tool_audit_trail: list[ToolAuditEntry] = Field(default_factory=list)
    validation_performed: bool = False
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    probable_root_cause: str | None = None
    inferred_conclusions: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    unresolved_questions: list[str] = Field(default_factory=list)
    abstained: bool = False
    escalated: bool = False
    escalation_reason: str | None = None
    fabricated_citations_caught: list[str] = Field(default_factory=list)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list)
    llm_usage: list[LLMUsageRecord] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

