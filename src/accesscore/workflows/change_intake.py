"""Scenario 1 (Primary): Durable AI Engineering Change & Rollout Intake Workflow.

LangGraph state machine with:
- Deterministic schema validation & idempotency guard
- Probabilistic AI risk classification via centralized LiteLLM ModelGateway
- Deterministic enterprise policy engine (AI cannot bypass approvals or risk floor)
- Bounded exponential-backoff retry on canary rollout execution + terminal FAILED state
- Automated deterministic canary verification checks
- Asynchronous durable LangGraph interrupt() human approval gate surviving process restarts,
  with explicit timeout/expiry (EXPIRED) and rejection (REJECTED) handling
"""

from __future__ import annotations

import logging
import os
import re
import socket
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from accesscore.gateway import ModelGateway
from accesscore.observability import emit_trace
from accesscore.persistence import StateStore
from accesscore.schemas import (
    ChangeRequest,
    HumanDecision,
    LLMUsageRecord,
    PolicyDecision,
    RiskClassification,
    RiskLevel,
    StageEvent,
    WorkflowRun,
)

logger = logging.getLogger("accesscore.s1")

RISK_ORDER: dict[RiskLevel, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}

SENSITIVE_PROD_SERVICES = frozenset(
    {
        "access-policy",
        "auth-service",
        "door-controller-gateway",
        "credential-store",
        "lock-firmware-ota",
    }
)
SENSITIVE_PROD_TYPES = frozenset({"access_policy", "firmware_rollout", "schema_migration"})
PROHIBITED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("drop table", re.compile(r"\bdrop\s+table\b")),
    ("disable auth", re.compile(r"\bdisable\s+auth\b")),
    ("bypass approval", re.compile(r"\bbypass[\s-]+approval\b")),
    ("disable mfa", re.compile(r"\bdisable[\s-]+mfa\b")),
)

CLASSIFY_SYSTEM_PROMPT = """You are an AI risk triage assistant for AccessCore, a cloud access-control platform.
Analyze the incoming engineering change request and return ONLY a valid JSON object matching:
{
  "risk_level": "low" | "medium" | "high" | "critical",
  "blast_radius": "<concise affected scope, <= 120 chars>",
  "summary": "<1-2 concise sentences, <= 300 chars>",
  "recommended_checks": ["<check_name>", ...],
  "ai_suggests_auto_approve": true | false
}
Be conservative on production authentication, firmware, access-policy, breaking API, or schema changes."""


class TransientRolloutError(RuntimeError):
    """Transient downstream rollout failure eligible for bounded retry."""


class SelfApprovalForbiddenError(PermissionError):
    """Raised when a change requester attempts to approve their own change."""


def _default_instance_name() -> str:
    return (
        os.getenv("INSTANCE_NAME")
        or os.getenv("CONTAINER_APP_REPLICA_NAME")
        or socket.gethostname()
        or "local"
    )


class ChangeGraphState(TypedDict, total=False):
    run_id: str
    created_at: str | None
    request: dict[str, Any]
    profile: str | None
    retry_delay_override: float | None
    status: str
    classification: dict[str, Any] | None
    policy_decision: dict[str, Any] | None
    requires_human_approval: bool
    approval_expires_at: str | None
    reviewer: str | None
    review_comment: str | None
    rollout_attempts: int
    rollout_output: dict[str, Any] | None
    verification_checks: list[dict[str, Any]]
    stage_history: list[dict[str, Any]]
    llm_usage: list[dict[str, Any]]
    error_message: str | None


def evaluate_deterministic_policy(
    req: ChangeRequest, classification: RiskClassification
) -> PolicyDecision:
    """Pure deterministic policy gate: AI classification informs but cannot downgrade floor."""
    reasons: list[str] = []
    effective_risk: RiskLevel = classification.risk_level
    requires_approval = False
    blocked = False
    ai_overridden = False

    combined_text = f"{req.title} {req.description}".lower()
    for label, pattern in PROHIBITED_PATTERNS:
        if pattern.search(combined_text):
            blocked = True
            effective_risk = "critical"
            requires_approval = True
            ai_overridden = True
            reasons.append(f"Blocked by hard security policy: prohibited operation '{label}'")

    if req.environment == "production":
        if req.service.lower() in SENSITIVE_PROD_SERVICES:
            requires_approval = True
            reasons.append(
                f"Production service '{req.service}' is tier-0 sensitive and mandates human approval"
            )
            if RISK_ORDER[effective_risk] < RISK_ORDER["high"]:
                effective_risk = "high"
                ai_overridden = True
                reasons.append("Deterministic risk floor raised effective risk to 'high'")
        if req.change_type in SENSITIVE_PROD_TYPES:
            requires_approval = True
            reasons.append(
                f"Production change_type '{req.change_type}' mandates human approval"
            )
            if RISK_ORDER[effective_risk] < RISK_ORDER["high"]:
                effective_risk = "high"
                ai_overridden = True
                reasons.append("Deterministic risk floor raised effective risk to 'high'")

    if RISK_ORDER[effective_risk] >= RISK_ORDER["high"]:
        requires_approval = True
        reasons.append(f"Effective risk '{effective_risk}' meets approval threshold (>= high)")

    if requires_approval and classification.ai_suggests_auto_approve:
        ai_overridden = True
        reasons.append("Overrode AI auto-approve suggestion: policy gate cannot be bypassed")

    if not reasons:
        reasons.append(
            f"Low/medium non-sensitive change in '{req.environment}' eligible for automated rollout"
        )

    return PolicyDecision(
        effective_risk=effective_risk,
        requires_human_approval=requires_approval,
        blocked=blocked,
        ai_overridden=ai_overridden,
        reasons=reasons,
    )


def default_rollout_runner(req: ChangeRequest, attempt: int) -> dict[str, Any]:
    """Synthetic canary deployment tool supporting deterministic transient fault injection."""
    if attempt <= req.simulate_transient_failures:
        raise TransientRolloutError(
            f"Synthetic staging/canary target '{req.service}' returned HTTP 503 on attempt {attempt}"
        )
    if req.simulate_canary_regression:
        return {
            "canary_id": f"canary-{req.service[:12]}-{attempt}",
            "environment": req.environment,
            "target_service": req.service,
            "p95_latency_ms": 212.0,
            "error_rate_pct": 4.2,
            "status": "canary_degraded",
            "access_grant_parity_ok": False,
        }
    return {
        "canary_id": f"canary-{req.service[:12]}-{attempt}",
        "environment": req.environment,
        "target_service": req.service,
        "p95_latency_ms": 38.4,
        "error_rate_pct": 0.0,
        "status": "canary_healthy",
    }


def _run_automated_verification(
    req: ChangeRequest, rollout_output: dict[str, Any]
) -> list[dict[str, Any]]:
    """Deterministic post-canary verification checks."""
    p95 = float(rollout_output.get("p95_latency_ms", 40.0))
    err_rate = float(rollout_output.get("error_rate_pct", 0.0))
    canary_status = str(rollout_output.get("status", "canary_healthy"))
    parity_ok = (
        bool(rollout_output.get("access_grant_parity_ok", True))
        and canary_status == "canary_healthy"
    )
    return [
        {
            "check": "latency_slo_under_150ms",
            "passed": p95 < 150.0,
            "observed": f"{p95} ms",
        },
        {
            "check": "error_rate_under_1pct",
            "passed": err_rate < 1.0,
            "observed": f"{err_rate}%",
        },
        {
            "check": "access_grant_parity_check",
            "passed": parity_ok,
            "observed": f"{req.service}@{req.environment} {canary_status}",
        },
    ]


class ChangeWorkflowService:
    """Public service seam for Scenario 1 durable workflow orchestration."""

    def __init__(
        self,
        *,
        database_url: str = "sqlite:///./data/accesscore.db",
        gateway: ModelGateway | None = None,
        store: StateStore | None = None,
        rollout_runner: Callable[[ChangeRequest, int], dict[str, Any]] | None = None,
        max_rollout_retries: int = 3,
        retry_base_delay_seconds: float = 0.01,
        clock: Callable[[], datetime] | None = None,
        instance_name: str | None = None,
    ) -> None:
        self._owns_store = store is None
        self.store = store or StateStore(database_url)
        self.gateway = gateway or ModelGateway()
        self.rollout_runner = rollout_runner or default_rollout_runner
        self.max_rollout_retries = max_rollout_retries
        self.retry_base_delay_seconds = retry_base_delay_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self.instance_name = instance_name or _default_instance_name()
        self._graph = self._build_graph()

    def _now(self) -> datetime:
        return self._clock()

    def _trace(
        self, event: str, *, run_id: str, level: int = logging.INFO, **fields: Any
    ) -> None:
        emit_trace(
            logger,
            event,
            run_id=run_id,
            level=level,
            sink=self.store.record_execution_log,
            instance=self.instance_name,
            **fields,
        )

    def _event(self, stage: str, status: str, detail: str) -> dict[str, Any]:
        return StageEvent(
            stage=stage,
            status=status,  # type: ignore[arg-type]
            detail=detail,
            timestamp=self._now(),
            instance=self.instance_name,
        ).model_dump(mode="json")

    def _rollback_detail(self, rollout_output: dict[str, Any] | None) -> str:
        canary_id = (rollout_output or {}).get("canary_id") or "canary"
        return f"Canary {canary_id} rolled back; previous version restored at 100% traffic"

    def _build_graph(self) -> Any:
        builder = StateGraph(ChangeGraphState)

        def classify_request(state: ChangeGraphState) -> ChangeGraphState:
            req = ChangeRequest.model_validate(state["request"])
            user_prompt = (
                f"Title: {req.title}\n"
                f"Service: {req.service}\n"
                f"Environment: {req.environment}\n"
                f"Change Type: {req.change_type}\n"
                f"Requester: {req.requester}\n"
                f"Description: {req.description}"
            )
            parsed, usage = self.gateway.complete_json(
                task="change_classify",
                system_prompt=CLASSIFY_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                run_id=state["run_id"],
                scenario="s1_workflow",
                profile=state.get("profile"),
                log_sink=self.store.record_execution_log,
            )
            classification = RiskClassification.model_validate(parsed)
            self.store.record_llm_usage(usage)
            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                stage="ai_classification",
                status="completed",
                ai_risk=classification.risk_level,
                ai_auto_approve=classification.ai_suggests_auto_approve,
                model=usage.litellm_model,
            )
            history = list(state.get("stage_history", []))
            history.append(
                self._event(
                    "ai_classification",
                    "completed",
                    f"AI classified risk={classification.risk_level} "
                    f"(auto_approve_suggestion={classification.ai_suggests_auto_approve}) "
                    f"via {usage.litellm_model}",
                )
            )
            usage_list = list(state.get("llm_usage", []))
            usage_list.append(usage.model_dump(mode="json"))
            return {
                "status": "RUNNING",
                "classification": classification.model_dump(mode="json"),
                "stage_history": history,
                "llm_usage": usage_list,
            }

        def evaluate_policy(state: ChangeGraphState) -> ChangeGraphState:
            req = ChangeRequest.model_validate(state["request"])
            classification = RiskClassification.model_validate(state["classification"])
            decision = evaluate_deterministic_policy(req, classification)
            history = list(state.get("stage_history", []))
            if decision.blocked:
                self._trace(
                    "s1_stage",
                    run_id=state["run_id"],
                    level=logging.WARNING,
                    stage="deterministic_policy",
                    status="rejected",
                    blocked=True,
                    effective_risk=decision.effective_risk,
                    ai_overridden=decision.ai_overridden,
                )
                history.append(
                    self._event("deterministic_policy", "rejected", "; ".join(decision.reasons))
                )
                return {
                    "status": "REJECTED",
                    "policy_decision": decision.model_dump(mode="json"),
                    "requires_human_approval": True,
                    "error_message": "; ".join(decision.reasons),
                    "stage_history": history,
                }
            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                stage="deterministic_policy",
                status="completed",
                effective_risk=decision.effective_risk,
                requires_approval=decision.requires_human_approval,
                ai_overridden=decision.ai_overridden,
            )
            history.append(
                self._event(
                    "deterministic_policy",
                    "completed",
                    f"effective_risk={decision.effective_risk}, "
                    f"requires_human_approval={decision.requires_human_approval}, "
                    f"ai_overridden={decision.ai_overridden}",
                )
            )
            return {
                "status": "RUNNING",
                "policy_decision": decision.model_dump(mode="json"),
                "requires_human_approval": decision.requires_human_approval,
                "stage_history": history,
            }

        def execute_rollout(state: ChangeGraphState) -> ChangeGraphState:
            req = ChangeRequest.model_validate(state["request"])
            history = list(state.get("stage_history", []))
            base_delay = float(state.get("retry_delay_override") or self.retry_base_delay_seconds)
            last_error = ""
            attempts = 0
            for attempt in range(1, self.max_rollout_retries + 1):
                attempts = attempt
                try:
                    output = self.rollout_runner(req, attempt)
                    self._trace(
                        "s1_stage",
                        run_id=state["run_id"],
                        stage="canary_rollout",
                        status="completed",
                        attempt=f"{attempt}/{self.max_rollout_retries}",
                        canary_id=output.get("canary_id"),
                        canary_status=output.get("status"),
                    )
                    history.append(
                        self._event(
                            "canary_rollout",
                            "completed",
                            f"Canary deployed on attempt {attempt}/{self.max_rollout_retries}",
                        )
                    )
                    return {
                        "status": "RUNNING",
                        "rollout_attempts": attempts,
                        "rollout_output": output,
                        "stage_history": history,
                    }
                except TransientRolloutError as exc:
                    last_error = str(exc)
                    attempt_status = "retried" if attempt < self.max_rollout_retries else "failed"
                    self._trace(
                        "s1_stage",
                        run_id=state["run_id"],
                        level=logging.WARNING,
                        stage="canary_rollout",
                        status=attempt_status,
                        attempt=f"{attempt}/{self.max_rollout_retries}",
                        reason="http_503",
                    )
                    history.append(
                        self._event(
                            "canary_rollout",
                            attempt_status,
                            f"Attempt {attempt}/{self.max_rollout_retries} failed: {last_error}",
                        )
                    )
                    # Persist intermediate retry progress so async pollers see each retry live.
                    created_dt = (
                        datetime.fromisoformat(state["created_at"])
                        if state.get("created_at")
                        else None
                    )
                    partial = self._state_to_run(
                        {
                            **state,
                            "status": "RUNNING",
                            "rollout_attempts": attempts,
                            "stage_history": history,
                        },
                        req,
                        created_at=created_dt,
                    )
                    self.store.save_workflow_run(partial)
                    if attempt < self.max_rollout_retries and base_delay > 0:
                        time.sleep(base_delay * (2 ** (attempt - 1)))

            return {
                "status": "FAILED",
                "rollout_attempts": attempts,
                "error_message": (
                    f"Rollout failed after {attempts} bounded attempts: {last_error}"
                ),
                "stage_history": history,
            }

        def verify_canary(state: ChangeGraphState) -> ChangeGraphState:
            req = ChangeRequest.model_validate(state["request"])
            checks = _run_automated_verification(req, state.get("rollout_output") or {})
            all_passed = all(c["passed"] for c in checks)
            history = list(state.get("stage_history", []))
            if not all_passed:
                failed_checks = ", ".join(c["check"] for c in checks if not c["passed"])
                self._trace(
                    "s1_stage",
                    run_id=state["run_id"],
                    level=logging.WARNING,
                    stage="automated_verification",
                    status="failed",
                    failed_checks=[c["check"] for c in checks if not c["passed"]],
                )
                history.append(
                    self._event(
                        "automated_verification",
                        "failed",
                        f"Canary verification failed: {failed_checks}",
                    )
                )
                return {
                    "status": "FAILED",
                    "verification_checks": checks,
                    "error_message": "Automated canary verification failed; canary rolled back",
                    "stage_history": history,
                }
            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                stage="automated_verification",
                status="completed",
                passed_checks=len(checks),
            )
            history.append(
                self._event(
                    "automated_verification",
                    "completed",
                    f"All {len(checks)} deterministic canary checks passed",
                )
            )
            next_updates: ChangeGraphState = {
                "verification_checks": checks,
                "stage_history": history,
            }
            if state.get("requires_human_approval"):
                expires_at = self._now() + timedelta(seconds=req.approval_timeout_seconds)
                next_updates["status"] = "AWAITING_APPROVAL"
                next_updates["approval_expires_at"] = expires_at.isoformat()
                self._trace(
                    "s1_stage",
                    run_id=state["run_id"],
                    stage="human_approval",
                    status="waiting",
                    expires_at=expires_at.isoformat(),
                )
                history.append(
                    self._event(
                        "human_approval",
                        "waiting",
                        f"Paused at durable checkpoint; expires at {expires_at.isoformat()}",
                    )
                )
            return next_updates

        def human_approval_gate(state: ChangeGraphState) -> ChangeGraphState:
            decision_payload = interrupt(
                {
                    "run_id": state["run_id"],
                    "approval_expires_at": state.get("approval_expires_at"),
                    "policy_decision": state.get("policy_decision"),
                }
            )
            decision = HumanDecision.model_validate(decision_payload)
            history = list(state.get("stage_history", []))
            expires_raw = state.get("approval_expires_at")
            if expires_raw:
                expires_at = datetime.fromisoformat(expires_raw)
                if self._now() > expires_at:
                    self._trace(
                        "s1_stage",
                        run_id=state["run_id"],
                        level=logging.WARNING,
                        stage="human_approval",
                        status="expired",
                        reviewer=decision.reviewer,
                    )
                    history.append(
                        self._event(
                            "human_approval",
                            "expired",
                            f"Approval window expired at {expires_at.isoformat()}",
                        )
                    )
                    return {
                        "status": "EXPIRED",
                        "reviewer": decision.reviewer,
                        "review_comment": decision.comment,
                        "error_message": "Human approval window expired before decision; canary rolled back",
                        "stage_history": history,
                    }

            if decision.decision == "reject":
                self._trace(
                    "s1_stage",
                    run_id=state["run_id"],
                    level=logging.WARNING,
                    stage="human_approval",
                    status="rejected",
                    reviewer=decision.reviewer,
                )
                history.append(
                    self._event(
                        "human_approval",
                        "rejected",
                        f"Rejected by {decision.reviewer}: {decision.comment or 'no comment'}",
                    )
                )
                return {
                    "status": "REJECTED",
                    "reviewer": decision.reviewer,
                    "review_comment": decision.comment,
                    "stage_history": history,
                }

            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                stage="human_approval",
                status="completed",
                reviewer=decision.reviewer,
            )

            history.append(
                self._event(
                    "human_approval",
                    "completed",
                    f"Approved by {decision.reviewer}: {decision.comment or 'approved'}",
                )
            )
            return {
                "status": "RUNNING",
                "reviewer": decision.reviewer,
                "review_comment": decision.comment,
                "stage_history": history,
            }

        def rollback_canary(state: ChangeGraphState) -> ChangeGraphState:
            rollout_output = state.get("rollout_output")
            if not rollout_output:
                return {}
            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                level=logging.WARNING,
                stage="canary_rollback",
                status="completed",
                canary_id=rollout_output.get("canary_id"),
                trigger_status=state.get("status"),
            )
            history = list(state.get("stage_history", []))
            history.append(
                self._event(
                    "canary_rollback",
                    "completed",
                    self._rollback_detail(rollout_output),
                )
            )
            return {"stage_history": history}

        def finalize_rollout(state: ChangeGraphState) -> ChangeGraphState:
            self._trace(
                "s1_stage",
                run_id=state["run_id"],
                stage="final_promotion",
                status="completed",
            )
            history = list(state.get("stage_history", []))
            history.append(
                self._event(
                    "final_promotion",
                    "completed",
                    "Change promoted and immutable audit record persisted",
                )
            )
            return {"status": "COMPLETED", "stage_history": history}

        def route_after_policy(state: ChangeGraphState) -> str:
            return END if state.get("status") == "REJECTED" else "execute_rollout"

        def route_after_rollout(state: ChangeGraphState) -> str:
            return END if state.get("status") == "FAILED" else "verify_canary"

        def route_after_verify(state: ChangeGraphState) -> str:
            if state.get("status") == "FAILED":
                return "rollback_canary"
            if state.get("requires_human_approval"):
                return "human_approval_gate"
            return "finalize_rollout"

        def route_after_approval(state: ChangeGraphState) -> str:
            if state.get("status") in {"EXPIRED", "REJECTED"}:
                return "rollback_canary"
            return "finalize_rollout"

        builder.add_node("classify_request", classify_request)
        builder.add_node("evaluate_policy", evaluate_policy)
        builder.add_node("execute_rollout", execute_rollout)
        builder.add_node("verify_canary", verify_canary)
        builder.add_node("human_approval_gate", human_approval_gate)
        builder.add_node("rollback_canary", rollback_canary)
        builder.add_node("finalize_rollout", finalize_rollout)

        builder.add_edge(START, "classify_request")
        builder.add_edge("classify_request", "evaluate_policy")
        builder.add_conditional_edges(
            "evaluate_policy",
            route_after_policy,
            {"execute_rollout": "execute_rollout", END: END},
        )
        builder.add_conditional_edges(
            "execute_rollout",
            route_after_rollout,
            {"verify_canary": "verify_canary", END: END},
        )
        builder.add_conditional_edges(
            "verify_canary",
            route_after_verify,
            {
                "human_approval_gate": "human_approval_gate",
                "finalize_rollout": "finalize_rollout",
                "rollback_canary": "rollback_canary",
            },
        )
        builder.add_conditional_edges(
            "human_approval_gate",
            route_after_approval,
            {"finalize_rollout": "finalize_rollout", "rollback_canary": "rollback_canary"},
        )
        builder.add_edge("rollback_canary", END)
        builder.add_edge("finalize_rollout", END)

        return builder.compile(checkpointer=self.store.checkpointer)

    def _state_to_run(
        self,
        state: dict[str, Any],
        req: ChangeRequest,
        created_at: datetime | None = None,
    ) -> WorkflowRun:
        now = self._now()
        return WorkflowRun(
            run_id=state["run_id"],
            idempotency_key=req.idempotency_key,
            status=state["status"],
            request=req,
            classification=(
                RiskClassification.model_validate(state["classification"])
                if state.get("classification")
                else None
            ),
            policy_decision=(
                PolicyDecision.model_validate(state["policy_decision"])
                if state.get("policy_decision")
                else None
            ),
            requires_human_approval=bool(state.get("requires_human_approval", False)),
            approval_expires_at=(
                datetime.fromisoformat(state["approval_expires_at"])
                if state.get("approval_expires_at")
                else None
            ),
            reviewer=state.get("reviewer"),
            review_comment=state.get("review_comment"),
            rollout_attempts=int(state.get("rollout_attempts", 0)),
            rollout_output=state.get("rollout_output"),
            verification_checks=list(state.get("verification_checks", [])),
            stage_history=[StageEvent.model_validate(e) for e in state.get("stage_history", [])],
            llm_usage=[LLMUsageRecord.model_validate(u) for u in state.get("llm_usage", [])],
            error_message=state.get("error_message"),
            duplicate_of_existing=False,
            created_at=created_at or now,
            updated_at=now,
        )

    def enqueue_change(self, req: ChangeRequest) -> tuple[WorkflowRun, bool]:
        """Persist an initial PENDING run (or return existing idempotent run) for async execution."""
        existing = self.store.get_workflow_by_idempotency_key(req.idempotency_key)
        if existing is not None:
            self._trace(
                "s1_idempotency_hit",
                run_id=existing.run_id,
                idempotency_key=req.idempotency_key,
                existing_status=existing.status,
            )
            return existing.model_copy(update={"duplicate_of_existing": True}), True

        run_id = f"chg-{uuid.uuid4().hex[:10]}"
        created_at = self._now()
        pending = WorkflowRun(
            run_id=run_id,
            idempotency_key=req.idempotency_key,
            status="PENDING",
            request=req,
            stage_history=[
                StageEvent(
                    stage="intake_validation",
                    status="completed",
                    detail=f"Accepted async request '{req.title}' (idempotency_key={req.idempotency_key})",
                    timestamp=created_at,
                    instance=self.instance_name,
                )
            ],
            created_at=created_at,
            updated_at=created_at,
        )
        self.store.save_workflow_run(pending)
        self._trace(
            "s1_run_accepted",
            run_id=run_id,
            idempotency_key=req.idempotency_key,
            service=req.service,
            environment=req.environment,
            change_type=req.change_type,
            requester=req.requester,
        )
        return pending, False

    def execute_enqueued(
        self,
        run_id: str,
        *,
        profile: str | None = None,
        retry_delay_override: float | None = None,
        reraise_errors: bool = False,
    ) -> WorkflowRun:
        """Run a previously enqueued PENDING workflow to completion or durable interrupt."""
        existing = self.store.get_workflow_run(run_id)
        if existing is None:
            raise KeyError(f"Workflow run '{run_id}' not found")

        req = existing.request
        running_run = existing.model_copy(
            update={"status": "RUNNING", "updated_at": self._now()}
        )
        self.store.save_workflow_run(running_run)

        initial_state: ChangeGraphState = {
            "run_id": run_id,
            "created_at": existing.created_at.isoformat(),
            "request": req.model_dump(mode="json"),
            "profile": profile,
            "retry_delay_override": retry_delay_override,
            "status": "RUNNING",
            "stage_history": [e.model_dump(mode="json") for e in existing.stage_history],
            "llm_usage": [],
            "verification_checks": [],
            "rollout_attempts": 0,
        }
        config = {"configurable": {"thread_id": run_id}}
        started_perf = time.perf_counter()
        self._trace(
            "s1_run_started",
            run_id=run_id,
            profile=profile or self.gateway.profile_name,
            service=req.service,
            environment=req.environment,
        )
        try:
            # Stream node updates so async pollers observe each completed stage in real time.
            last_state: dict[str, Any] = dict(initial_state)
            for state_snap in self._graph.stream(
                initial_state, config=config, stream_mode="values"
            ):
                last_state = state_snap
                snap_run = self._state_to_run(
                    last_state, req, created_at=existing.created_at
                )
                self.store.save_workflow_run(snap_run)
            final_run = self._state_to_run(last_state, req, created_at=existing.created_at)
            self.store.save_workflow_run(final_run)
            self._trace(
                "s1_run_finished",
                run_id=run_id,
                status=final_run.status,
                stages=len(final_run.stage_history),
                rollout_attempts=final_run.rollout_attempts,
                llm_calls=len(final_run.llm_usage),
                cost_usd=round(sum(u.estimated_cost_usd for u in final_run.llm_usage), 6),
                duration_ms=round((time.perf_counter() - started_perf) * 1000.0, 1),
            )
            return final_run
        except Exception as exc:  # noqa: BLE001
            self._trace(
                "s1_execution_error",
                run_id=run_id,
                level=logging.ERROR,
                err=type(exc).__name__,
                detail=str(exc),
            )
            failed_history = list(existing.stage_history) + [
                StageEvent(
                    stage="workflow_runtime",
                    status="failed",
                    detail=f"Unhandled error: {exc}",
                    timestamp=self._now(),
                    instance=self.instance_name,
                )
            ]
            failed = existing.model_copy(
                update={
                    "status": "FAILED",
                    "error_message": str(exc),
                    "stage_history": failed_history,
                    "updated_at": self._now(),
                }
            )
            self.store.save_workflow_run(failed)
            if reraise_errors:
                raise
            return failed

    def submit_change(self, req: ChangeRequest, *, profile: str | None = None) -> WorkflowRun:
        pending, is_duplicate = self.enqueue_change(req)
        if is_duplicate:
            return pending
        return self.execute_enqueued(pending.run_id, profile=profile, reraise_errors=True)

    def submit_decision(self, run_id: str, decision: HumanDecision) -> WorkflowRun:
        existing = self.store.get_workflow_run(run_id)
        if existing is None:
            raise KeyError(f"Workflow run '{run_id}' not found")
        if existing.status != "AWAITING_APPROVAL":
            raise ValueError(
                f"Workflow run '{run_id}' is in status '{existing.status}', not AWAITING_APPROVAL"
            )
        if (
            decision.decision == "approve"
            and decision.reviewer.strip().lower() == existing.request.requester.strip().lower()
        ):
            self._trace(
                "s1_self_approval_forbidden",
                run_id=run_id,
                level=logging.WARNING,
                requester=existing.request.requester,
                reviewer=decision.reviewer,
            )
            raise SelfApprovalForbiddenError(
                f"Requester '{existing.request.requester}' cannot approve their own change. "
                "Run remains AWAITING_APPROVAL."
            )
        self._trace(
            "s1_checkpoint_resumed",
            run_id=run_id,
            decision=decision.decision,
            reviewer=decision.reviewer,
        )
        config = {"configurable": {"thread_id": run_id}}
        resumed_state = self._graph.invoke(
            Command(resume=decision.model_dump(mode="json")),
            config=config,
        )
        run = self._state_to_run(resumed_state, existing.request, created_at=existing.created_at)
        self.store.save_workflow_run(run)
        self._trace(
            "s1_run_finished",
            run_id=run_id,
            status=run.status,
            stages=len(run.stage_history),
            llm_calls=len(run.llm_usage),
            resumed=True,
        )
        return run

    def expire_if_overdue(self, run: WorkflowRun) -> WorkflowRun:
        """Deterministically transition unanswered overdue AWAITING_APPROVAL runs to EXPIRED
        in both workflow_runs and the durable LangGraph checkpointer.
        """
        if (
            run.status == "AWAITING_APPROVAL"
            and run.approval_expires_at is not None
            and self._now() > run.approval_expires_at
        ):
            now = self._now()
            expired_history = list(run.stage_history) + [
                StageEvent(
                    stage="human_approval",
                    status="expired",
                    detail=(
                        f"Approval window expired at {run.approval_expires_at.isoformat()} "
                        "without human decision"
                    ),
                    timestamp=now,
                    instance=self.instance_name,
                )
            ]
            has_canary = run.rollout_output is not None
            if has_canary:
                expired_history.append(
                    StageEvent(
                        stage="canary_rollback",
                        status="completed",
                        detail=self._rollback_detail(run.rollout_output),
                        timestamp=now,
                        instance=self.instance_name,
                    )
                )
            err_msg = (
                "Human approval window expired before decision; canary rolled back"
                if has_canary
                else "Human approval window expired before decision"
            )
            expired = run.model_copy(
                update={
                    "status": "EXPIRED",
                    "error_message": err_msg,
                    "stage_history": expired_history,
                    "updated_at": now,
                }
            )
            self.store.save_workflow_run(expired)
            config = {"configurable": {"thread_id": run.run_id}}
            self._graph.update_state(
                config,
                {
                    "status": "EXPIRED",
                    "error_message": expired.error_message,
                    "stage_history": [e.model_dump(mode="json") for e in expired_history],
                },
                as_node="rollback_canary" if has_canary else "human_approval_gate",
            )
            self._trace(
                "s1_approval_expired_on_read",
                run_id=run.run_id,
                level=logging.WARNING,
                canary_rolled_back=has_canary,
            )
            return expired
        return run

    def get_run(self, run_id: str) -> WorkflowRun | None:
        run = self.store.get_workflow_run(run_id)
        if run is None:
            return None
        return self.expire_if_overdue(run)

    def list_runs(self, limit: int = 50) -> list[WorkflowRun]:
        return [self.expire_if_overdue(r) for r in self.store.list_workflow_runs(limit=limit)]

    def close(self) -> None:
        if self._owns_store:
            self.store.close()
