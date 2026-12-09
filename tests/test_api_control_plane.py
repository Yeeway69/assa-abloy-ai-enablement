"""HTTP integration tests for the FastAPI REST API & single-URL Web Control Plane."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from accesscore.api import create_app
from accesscore.gateway import ModelGateway
from accesscore.persistence import StateStore


class MultiScenarioFakeTransport:
    """Routes fake LiteLLM JSON replies for both S1 and S2 tasks."""

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        sys_msg = kwargs["messages"][0]["content"].lower()
        if "tools" in kwargs:
            tool_replies = sum(1 for m in kwargs["messages"] if m.get("role") == "tool")
            if tool_replies == 0:
                return {
                    "id": "fake-http-tool-1",
                    "model": kwargs["model"],
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc-http-1",
                                        "type": "function",
                                        "function": {
                                            "name": "query_application_logs",
                                            "arguments": json.dumps(
                                                {
                                                    "service": "door-controller-gateway",
                                                    "query": "504 timeout pool",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 250, "completion_tokens": 60},
                }
            if tool_replies == 1:
                return {
                    "id": "fake-http-tool-2",
                    "model": kwargs["model"],
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc-http-2",
                                        "type": "function",
                                        "function": {
                                            "name": "inspect_service_config_and_code",
                                            "arguments": json.dumps(
                                                {
                                                    "service": "door-controller-gateway",
                                                    "query": "pool v2.14",
                                                }
                                            ),
                                        },
                                    },
                                    {
                                        "id": "tc-http-3",
                                        "type": "function",
                                        "function": {
                                            "name": "query_telemetry_metrics",
                                            "arguments": json.dumps(
                                                {
                                                    "service": "door-controller-gateway",
                                                    "query": "pool latency",
                                                }
                                            ),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 310, "completion_tokens": 75},
                }
            return {
                "id": "fake-http-tool-done",
                "model": kwargs["model"],
                "choices": [{"message": {"role": "assistant", "content": "Done collecting."}}],
                "usage": {"prompt_tokens": 280, "completion_tokens": 25},
            }
        if "risk triage" in sys_msg:
            payload = {
                "risk_level": "low",
                "blast_radius": "staging",
                "summary": "AI triage summary.",
                "recommended_checks": ["health_probe"],
                "ai_suggests_auto_approve": True,
            }
        elif "parse and summarize" in sys_msg:
            payload = {
                "summary": "door-controller-gateway 504 timeouts after v2.14.0.",
                "affected_service": "door-controller-gateway",
                "error_indicators": ["504", "timeout", "v2.14.0"],
                "severity": "sev1",
            }
        elif "investigation plan" in sys_msg:
            payload = {
                "steps": ["Check logs", "Check config", "Check metrics"],
                "initial_tools": [
                    {
                        "tool": "query_application_logs",
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool",
                    },
                    {
                        "tool": "inspect_service_config_and_code",
                        "service": "door-controller-gateway",
                        "query": "pool v2.14",
                    },
                ],
                "validation_tool": {
                    "tool": "query_telemetry_metrics",
                    "service": "door-controller-gateway",
                    "query": "pool latency",
                },
            }
        else:
            payload = {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "DB pool max dropped from 80 to 20 in v2.14.0.",
                        "supporting_evidence_ids": ["LOG-101", "CFG-101", "MET-101"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    }
                ],
                "probable_root_cause": "DB_POOL_MAX lowered to 20 exhausted connections.",
                "inferred_conclusions": ["Pool 100% saturated in MET-101 matching LOG-101."],
                "confidence": 0.91,
                "unresolved_questions": [],
                "abstain": False,
                "escalate": False,
                "escalation_reason": None,
                "recommended_actions": [
                    {
                        "action": "Rollback DB_POOL_MAX to 80",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            }
        return {
            "id": "fake-http",
            "model": kwargs["model"],
            "choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 90},
        }


def _client(tmp_path: Path, *, instance_name: str = "test-srv-1") -> TestClient:
    store = StateStore(f"sqlite:///{tmp_path / 'api.db'}")
    gateway = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile="optimized",
        spend_cap_usd=15.0,
        completion_fn=MultiScenarioFakeTransport(),
    )
    app = create_app(store=store, gateway=gateway, instance_name=instance_name)
    return TestClient(app)


def test_control_plane_ui_and_health(tmp_path: Path) -> None:
    client = _client(tmp_path, instance_name="srv-health-1")
    ui = client.get("/")
    assert ui.status_code == 200
    assert "AccessCore" in ui.text

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["database_backend"] == "sqlite"
    assert body["instance"] == "srv-health-1"
    assert isinstance(body["started_at"], str) and len(body["started_at"]) >= 20


def test_s1_http_lifecycle_approval_and_idempotency(tmp_path: Path) -> None:
    client = _client(tmp_path)
    req = {
        "idempotency_key": "http-chg-001",
        "title": "Update production JWT window",
        "service": "access-policy",
        "environment": "production",
        "change_type": "access_policy",
        "description": "Tighten JWT window for production gateway.",
        "requester": "alice@accesscore.example",
    }
    res1 = client.post("/api/v1/workflows/changes", json=req)
    assert res1.status_code == 200
    run1 = res1.json()
    assert run1["status"] == "AWAITING_APPROVAL"
    assert run1["policy_decision"]["ai_overridden"] is True

    # Replay same idempotency_key -> duplicate prevented
    res_dup = client.post("/api/v1/workflows/changes", json=req)
    assert res_dup.status_code == 200
    assert res_dup.json()["run_id"] == run1["run_id"]
    assert res_dup.json()["duplicate_of_existing"] is True

    # Approve via HTTP -> completes from durable checkpoint
    res_app = client.post(
        f"/api/v1/workflows/changes/{run1['run_id']}/decision",
        json={"decision": "approve", "reviewer": "lead@accesscore.example", "comment": "Ship"},
    )
    assert res_app.status_code == 200
    assert res_app.json()["status"] == "COMPLETED"


def test_s1_async_mode_returns_202_and_completes_in_background(tmp_path: Path) -> None:
    client = _client(tmp_path)
    req = {
        "idempotency_key": "http-async-001",
        "title": "Async staging telemetry sampling update",
        "service": "telemetry-collector",
        "environment": "staging",
        "change_type": "config_update",
        "description": "Tests HTTP 202 background worker execution and status polling.",
        "requester": "alice@accesscore.example",
    }
    res = client.post("/api/v1/workflows/changes?async_mode=true", json=req)
    assert res.status_code == 202
    initial = res.json()
    assert initial["status"] == "PENDING"

    # TestClient runs FastAPI BackgroundTasks before returning; polling GET shows completed state
    polled = client.get(f"/api/v1/workflows/changes/{initial['run_id']}")
    assert polled.status_code == 200
    assert polled.json()["status"] == "COMPLETED"


def test_s2_http_investigation_and_telemetry_summary(tmp_path: Path) -> None:
    client = _client(tmp_path)
    samples = client.get("/api/v1/incidents/samples")
    assert samples.status_code == 200
    assert len(samples.json()) >= 3

    inv = client.post("/api/v1/incidents/investigate", json=samples.json()[0])
    assert inv.status_code == 200
    report = inv.json()
    assert report["status"] == "COMPLETED"
    assert report["validation_performed"] is True
    assert len(report["sources_inspected"]) >= 3

    telem = client.get("/api/v1/telemetry/summary")
    assert telem.status_code == 200
    summary = telem.json()
    assert summary["total_calls"] >= 4
    assert summary["persisted_total_cost_usd"] > 0


def test_s1_requester_cannot_self_approve_but_can_reject(tmp_path: Path) -> None:
    client = _client(tmp_path)
    req = {
        "idempotency_key": "http-sod-001",
        "title": "Update production JWT window",
        "service": "access-policy",
        "environment": "production",
        "change_type": "access_policy",
        "description": "Tighten JWT window for production gateway.",
        "requester": "alice@accesscore.example",
    }
    res = client.post("/api/v1/workflows/changes", json=req)
    assert res.status_code == 200
    run_id = res.json()["run_id"]
    assert res.json()["status"] == "AWAITING_APPROVAL"

    # Self-approval (case-insensitive & whitespace-trimmed) -> HTTP 403, stays AWAITING_APPROVAL
    res_self = client.post(
        f"/api/v1/workflows/changes/{run_id}/decision",
        json={
            "decision": "approve",
            "reviewer": "  ALICE@AccessCore.Example ",
            "comment": "LGTM",
        },
    )
    assert res_self.status_code == 403
    assert "cannot approve their own change" in res_self.json()["detail"].lower()

    still_waiting = client.get(f"/api/v1/workflows/changes/{run_id}")
    assert still_waiting.status_code == 200
    assert still_waiting.json()["status"] == "AWAITING_APPROVAL"

    # Requester rejecting their own change is allowed -> REJECTED + canary_rollback
    res_rej = client.post(
        f"/api/v1/workflows/changes/{run_id}/decision",
        json={
            "decision": "reject",
            "reviewer": "alice@accesscore.example",
            "comment": "Withdrawing change",
        },
    )
    assert res_rej.status_code == 200
    body = res_rej.json()
    assert body["status"] == "REJECTED"
    assert any(e["stage"] == "canary_rollback" for e in body["stage_history"])
