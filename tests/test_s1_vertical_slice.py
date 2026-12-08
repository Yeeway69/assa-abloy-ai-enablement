"""Vertical-slice integration tests for Scenario 1 (AI Workflow Orchestration).

Tests exercise the public ChangeWorkflowService seam with a deterministic
injected LiteLLM transport fake (zero live API spend) and real SQLite
LangGraph checkpointing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from accesscore.gateway import ModelGateway, SpendCapExceededError
from accesscore.schemas import ChangeRequest, HumanDecision
from accesscore.workflows.change_intake import (
    ChangeWorkflowService,
    TransientRolloutError,
)


class FakeLiteLLMTransport:
    """Minimal stand-in for litellm.completion returning OpenAI-shaped dicts."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.payload = payload or {
            "risk_level": "low",
            "blast_radius": "single-staging-service",
            "summary": "Routine non-breaking logging level adjustment in staging.",
            "recommended_checks": ["health_probe", "error_rate_check"],
            "ai_suggests_auto_approve": True,
        }

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "id": f"fake-{len(self.calls)}",
            "model": kwargs["model"],
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(self.payload),
                    }
                }
            ],
            "usage": {"prompt_tokens": 420, "completion_tokens": 110},
        }


def _make_service(
    tmp_path: Path,
    transport: FakeLiteLLMTransport,
    *,
    profile: str = "optimized",
    spend_cap_usd: float = 15.0,
    rollout_runner: Any | None = None,
    clock: Any | None = None,
) -> ChangeWorkflowService:
    db_url = f"sqlite:///{tmp_path / 'state.db'}"
    gateway = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile=profile,
        spend_cap_usd=spend_cap_usd,
        completion_fn=transport,
    )
    return ChangeWorkflowService(
        database_url=db_url,
        gateway=gateway,
        rollout_runner=rollout_runner,
        clock=clock,
    )


def test_s1_happy_path_low_risk_completes_with_litellm_telemetry(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    svc = _make_service(tmp_path, transport, profile="optimized")

    req = ChangeRequest(
        idempotency_key="chg-happy-001",
        title="Enable debug telemetry sampling in staging",
        service="telemetry-collector",
        environment="staging",
        change_type="config_update",
        description="Increase trace sampling from 5% to 10% in staging.",
        requester="alice@accesscore.example",
    )
    run = svc.submit_change(req)

    assert run.status == "COMPLETED"
    assert run.requires_human_approval is False
    assert run.classification is not None
    assert run.classification.risk_level == "low"
    assert len(run.stage_history) >= 4
    assert len(transport.calls) == 1
    assert "haiku" in transport.calls[0]["model"]
    assert len(run.llm_usage) == 1
    assert run.llm_usage[0].estimated_cost_usd > 0


def test_s1_deterministic_policy_blocks_ai_approval_bypass_and_resumes_after_restart(
    tmp_path: Path,
) -> None:
    """AI claims low risk + auto-approve on a prod access-policy change.
    Deterministic policy MUST force human approval, persist across a full service
    restart, and resume from checkpoint without re-calling the LLM.
    """
    # Adversarial LLM trying to downgrade a critical prod access-policy change
    transport = FakeLiteLLMTransport(
        payload={
            "risk_level": "low",
            "blast_radius": "minor",
            "summary": "Looks harmless to me, auto-approve!",
            "recommended_checks": ["health_probe"],
            "ai_suggests_auto_approve": True,
        }
    )
    svc1 = _make_service(tmp_path, transport, profile="baseline")

    req = ChangeRequest(
        idempotency_key="chg-prod-policy-001",
        title="Update production door-unlock JWT signing policy",
        service="access-policy",
        environment="production",
        change_type="access_policy",
        description="Rotate key acceptance window for building-entry gateway.",
        requester="bob@accesscore.example",
    )
    paused = svc1.submit_change(req)

    assert paused.status == "AWAITING_APPROVAL"
    assert paused.requires_human_approval is True
    assert paused.policy_decision is not None
    assert paused.policy_decision.effective_risk == "high"
    assert paused.policy_decision.ai_overridden is True
    assert len(transport.calls) == 1
    assert "sonnet" in transport.calls[0]["model"]

    # Simulate full process restart: brand-new service instance on the same SQLite DB
    svc1.close()
    svc2 = _make_service(tmp_path, transport, profile="baseline")

    reloaded = svc2.get_run(paused.run_id)
    assert reloaded is not None
    assert reloaded.status == "AWAITING_APPROVAL"

    completed = svc2.submit_decision(
        paused.run_id,
        HumanDecision(decision="approve", reviewer="lead@accesscore.example", comment="Verified."),
    )
    assert completed.status == "COMPLETED"
    assert completed.reviewer == "lead@accesscore.example"
    # Proof of checkpoint resume: LLM classification node did NOT re-run after restart!
    assert len(transport.calls) == 1
    svc2.close()


def test_s1_idempotency_prevents_duplicate_processing(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    svc = _make_service(tmp_path, transport)
    req = ChangeRequest(
        idempotency_key="chg-idem-999",
        title="Tune metrics batch interval",
        service="telemetry-collector",
        environment="staging",
        change_type="config_update",
        description="Adjust flush interval from 10s to 15s.",
        requester="alice@accesscore.example",
    )
    first = svc.submit_change(req)
    second = svc.submit_change(req)

    assert second.run_id == first.run_id
    assert second.duplicate_of_existing is True
    assert len(transport.calls) == 1
    svc.close()


def test_s1_bounded_retry_recovers_then_permanent_failure_enters_failed_state(
    tmp_path: Path,
) -> None:
    transport = FakeLiteLLMTransport()
    attempts = {"transient": 0, "permanent": 0}

    def flaky_then_ok(_req: ChangeRequest, attempt: int) -> dict[str, Any]:
        attempts["transient"] += 1
        if attempt < 2:
            raise TransientRolloutError("Staging gateway returned HTTP 503")
        return {"canary_id": "cn-ok-2", "latency_ms": 42}

    svc_ok = _make_service(tmp_path, transport, rollout_runner=flaky_then_ok)
    recovered = svc_ok.submit_change(
        ChangeRequest(
            idempotency_key="chg-retry-ok",
            title="Transient retry test",
            service="telemetry-collector",
            environment="staging",
            change_type="config_update",
            description="Should succeed on retry #2.",
            requester="alice@accesscore.example",
        )
    )
    assert recovered.status == "COMPLETED"
    assert recovered.rollout_attempts == 2
    svc_ok.close()

    def always_down(_req: ChangeRequest, _attempt: int) -> dict[str, Any]:
        attempts["permanent"] += 1
        raise TransientRolloutError("Downstream rollout API unreachable")

    svc_fail = _make_service(tmp_path, transport, rollout_runner=always_down)
    failed = svc_fail.submit_change(
        ChangeRequest(
            idempotency_key="chg-retry-fail",
            title="Exhausted retry test",
            service="telemetry-collector",
            environment="staging",
            change_type="config_update",
            description="Should exhaust retries cleanly.",
            requester="alice@accesscore.example",
        )
    )
    assert failed.status == "FAILED"
    assert failed.rollout_attempts == 3
    assert failed.error_message is not None and "unreachable" in failed.error_message.lower()
    svc_fail.close()


def test_s1_approval_timeout_and_rejection_paths(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    current = {"t": now}
    svc = _make_service(tmp_path, transport, clock=lambda: current["t"])

    # Case A: Approval arrives after expiry -> EXPIRED
    paused_exp = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-exp-001",
            title="Firmware canary rollout",
            service="door-controller-gateway",
            environment="production",
            change_type="firmware_rollout",
            description="Roll out firmware v4.2 to 5% of locks.",
            requester="carol@accesscore.example",
            approval_timeout_seconds=60,
        )
    )
    assert paused_exp.status == "AWAITING_APPROVAL"
    current["t"] = now + timedelta(seconds=120)
    expired = svc.submit_decision(
        paused_exp.run_id,
        HumanDecision(decision="approve", reviewer="lead@accesscore.example", comment="Too late"),
    )
    assert expired.status == "EXPIRED"

    # Case B: Explicit human rejection -> REJECTED
    current["t"] = now
    paused_rej = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-rej-001",
            title="Schema migration in prod",
            service="credential-store",
            environment="production",
            change_type="schema_migration",
            description="Add index on credential_grants.",
            requester="carol@accesscore.example",
            approval_timeout_seconds=600,
        )
    )
    rejected = svc.submit_decision(
        paused_rej.run_id,
        HumanDecision(decision="reject", reviewer="lead@accesscore.example", comment="Wait for window"),
    )
    assert rejected.status == "REJECTED"
    svc.close()


def test_s1_unanswered_approval_expires_on_read_and_blocks_late_decision(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    current = {"t": now}
    svc = _make_service(tmp_path, transport, clock=lambda: current["t"])

    paused = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-unanswered-exp-001",
            title="Prod access policy change with no responder",
            service="access-policy",
            environment="production",
            change_type="access_policy",
            description="Tighten JWT window; nobody ever submits approve/reject.",
            requester="carol@accesscore.example",
            approval_timeout_seconds=60,
        )
    )
    assert paused.status == "AWAITING_APPROVAL"

    # Advance clock past expiry without submitting any decision
    current["t"] = now + timedelta(seconds=90)

    checked = svc.get_run(paused.run_id)
    assert checked is not None
    assert checked.status == "EXPIRED"
    assert any(e.stage == "human_approval" and e.status == "expired" for e in checked.stage_history)

    # LangGraph checkpointer must agree with workflow_runs (no longer interrupted)
    ckpt_state = svc._graph.get_state({"configurable": {"thread_id": paused.run_id}})
    assert ckpt_state.next == ()
    assert ckpt_state.values.get("status") == "EXPIRED"

    listed = svc.list_runs()
    assert listed[0].run_id == paused.run_id
    assert listed[0].status == "EXPIRED"

    with pytest.raises(ValueError, match="EXPIRED"):
        svc.submit_decision(
            paused.run_id,
            HumanDecision(decision="approve", reviewer="late@accesscore.example", comment="Too late"),
        )
    svc.close()


def test_s1_degraded_canary_fails_parity_verification(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()

    def degraded_canary(_req: ChangeRequest, _attempt: int) -> dict[str, Any]:
        return {
            "canary_id": "cn-bad-1",
            "p95_latency_ms": 42.0,
            "error_rate_pct": 0.0,
            "status": "canary_degraded",
            "access_grant_parity_ok": False,
        }

    svc = _make_service(tmp_path, transport, rollout_runner=degraded_canary)
    run = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-parity-fail-001",
            title="Staging rollout with grant parity drift",
            service="telemetry-collector",
            environment="staging",
            change_type="config_update",
            description="Verifies access_grant_parity_check inspects rollout telemetry.",
            requester="alice@accesscore.example",
        )
    )
    assert run.status == "FAILED"
    parity = next(c for c in run.verification_checks if c["check"] == "access_grant_parity_check")
    assert parity["passed"] is False
    svc.close()


def test_litellm_gateway_enforces_hard_spend_cap(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    gateway = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile="baseline",
        spend_cap_usd=0.0001,
        completion_fn=transport,
    )
    with pytest.raises(SpendCapExceededError):
        gateway.complete_json(
            task="change_classify",
            system_prompt="Classify change.",
            user_prompt="Big prompt " * 200,
        )
    assert len(transport.calls) == 0
