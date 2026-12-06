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


class RiskClassification(BaseModel):
    """Structured LLM output for change risk enrichment."""

    risk_level: RiskLevel
    blast_radius: str = Field(min_length=2, max_length=200)
    summary: str = Field(min_length=5, max_length=600)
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
