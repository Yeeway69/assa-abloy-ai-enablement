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
    instance_name: str | None = None,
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
        instance_name=instance_name,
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
    assert [e.stage for e in expired.stage_history[-2:]] == ["human_approval", "canary_rollback"]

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


def test_s1_canary_rollback_on_post_canary_failures_and_absent_pre_canary(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    current = {"t": now}
    svc = _make_service(tmp_path, transport, clock=lambda: current["t"], instance_name="srv-a")

    # 1. Policy block (no canary deployed) -> REJECTED, NO canary_rollback
    blocked = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-rb-blocked",
            title="Cleanup audit data",
            service="audit-store",
            environment="production",
            change_type="schema_migration",
            description="Run drop table audit_2024 immediately.",
            requester="alice@accesscore.example",
        )
    )
    assert blocked.status == "REJECTED"
    assert not any(e.stage == "canary_rollback" for e in blocked.stage_history)

    # 2. Retry exhaustion (no canary deployed) -> FAILED, NO canary_rollback
    exhausted = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-rb-exhaust",
            title="Flaky staging deploy",
            service="telemetry-collector",
            environment="staging",
            change_type="config_update",
            description="Simulates 3 transient 503 failures.",
            requester="alice@accesscore.example",
            simulate_transient_failures=3,
        )
    )
    assert exhausted.status == "FAILED"
    assert not any(e.stage == "canary_rollback" for e in exhausted.stage_history)

    # 3. Reviewer rejection after canary -> REJECTED + canary_rollback after human_approval
    paused_rej = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-rb-rej",
            title="Prod policy change for rejection",
            service="access-policy",
            environment="production",
            change_type="access_policy",
            description="Adjust JWT signing window in prod.",
            requester="alice@accesscore.example",
        )
    )
    rejected = svc.submit_decision(
        paused_rej.run_id,
        HumanDecision(decision="reject", reviewer="lead@accesscore.example", comment="Hold"),
    )
    assert rejected.status == "REJECTED"
    stages_rej = [e.stage for e in rejected.stage_history]
    assert stages_rej[-2:] == ["human_approval", "canary_rollback"]

    # 4. Expiry found on read after canary -> EXPIRED + canary_rollback after human_approval
    paused_exp = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-rb-exp",
            title="Prod policy change for expiry",
            service="access-policy",
            environment="production",
            change_type="access_policy",
            description="Adjust JWT signing window with short timeout.",
            requester="alice@accesscore.example",
            approval_timeout_seconds=30,
        )
    )
    current["t"] = now + timedelta(seconds=60)
    expired = svc.get_run(paused_exp.run_id)
    assert expired is not None
    assert expired.status == "EXPIRED"
    assert [e.stage for e in expired.stage_history[-2:]] == ["human_approval", "canary_rollback"]
    stages_exp = [e.stage for e in expired.stage_history]
    assert stages_exp[-2:] == ["human_approval", "canary_rollback"]
    svc.close()


def test_s1_simulate_canary_regression_fails_checks_and_rolls_back(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    svc = _make_service(tmp_path, transport, instance_name="srv-reg")

    run = svc.submit_change(
        ChangeRequest(
            idempotency_key="chg-canary-reg-001",
            title="Raise unlock handler concurrency in staging",
            service="door-controller-gateway",
            environment="staging",
            change_type="config_update",
            description="Doubles worker concurrency to benchmark throughput.",
            requester="alice@accesscore.example",
            simulate_canary_regression=True,
        )
    )
    assert run.status == "FAILED"
    assert run.rollout_output is not None
    assert run.rollout_output["status"] == "canary_degraded"
    assert any(not c["passed"] for c in run.verification_checks)
    stages = [e.stage for e in run.stage_history]
    assert stages[-2:] == ["automated_verification", "canary_rollback"]
    assert run.stage_history[-2].status == "failed"
    assert run.stage_history[-1].status == "completed"
    svc.close()


def test_s1_stage_events_record_instance_and_load_legacy_records(tmp_path: Path) -> None:
    transport = FakeLiteLLMTransport()
    svc1 = _make_service(tmp_path, transport, instance_name="srv-a1")

    paused = svc1.submit_change(
        ChangeRequest(
            idempotency_key="chg-inst-001",
            title="Prod JWT window change across instances",
            service="access-policy",
            environment="production",
            change_type="access_policy",
            description="Verify per-event instance tracking across restart.",
            requester="alice@accesscore.example",
        )
    )
    assert all(e.instance == "srv-a1" for e in paused.stage_history)
    svc1.close()

    # Resume from a second server instance
    svc2 = _make_service(tmp_path, transport, instance_name="srv-b7")
    resumed = svc2.submit_decision(
        paused.run_id,
        HumanDecision(decision="approve", reviewer="lead@accesscore.example", comment="OK"),
    )
    assert resumed.status == "COMPLETED"
    assert resumed.stage_history[0].instance == "srv-a1"
    assert resumed.stage_history[-1].instance == "srv-b7"

    # Insert a legacy record without 'instance' or 'simulate_canary_regression' and verify load
    legacy_payload = resumed.model_dump(mode="json")
    legacy_payload["run_id"] = "chg-legacy0001"
    legacy_payload["idempotency_key"] = "chg-legacy-key"
    legacy_payload["request"].pop("simulate_canary_regression", None)
    for ev in legacy_payload["stage_history"]:
        ev.pop("instance", None)
    with svc2.store._lock:
        cur = svc2.store._conn.cursor()
        cur.execute(
            "INSERT INTO workflow_runs (run_id, idempotency_key, status, payload_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                legacy_payload["run_id"],
                legacy_payload["idempotency_key"],
                legacy_payload["status"],
                json.dumps(legacy_payload),
                legacy_payload["created_at"],
                legacy_payload["updated_at"],
            ),
        )
        svc2.store._conn.commit()
        cur.close()

    loaded = svc2.get_run("chg-legacy0001")
    assert loaded is not None
    assert loaded.request.simulate_canary_regression is False
    assert all(e.instance is None for e in loaded.stage_history)
    svc2.close()
