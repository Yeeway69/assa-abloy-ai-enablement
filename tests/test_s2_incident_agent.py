"""Vertical-slice integration tests for Scenario 2 (AI Incident Investigation Agent).

Verifies:
- Multi-source read-only tool investigation (>=2 sources) + audit trail
- Competing hypotheses + mandatory cross-source validation step
- Clear separation of observed evidence, inferred conclusions, confidence, unresolved questions
- Code-enforced anti-fabrication citation guard (catches invented log/config IDs)
- Calibrated abstention & escalation on insufficient/conflicting/out-of-authority evidence
- High-impact remediation recommended for engineer review, never auto-executed
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from accesscore.agents.incident_investigator import IncidentInvestigationService
from accesscore.gateway import ModelGateway
from accesscore.schemas import IncidentRequest


class SequenceFakeTransport:
    """Deterministic step-by-step LiteLLM transport returning scripted JSON & native tool_calls."""

    def __init__(
        self,
        responses_by_task: dict[str, dict[str, Any]],
        tool_turns: list[list[dict[str, Any]]] | None = None,
    ) -> None:
        self.responses_by_task = responses_by_task
        self.tool_turns = list(tool_turns or [])
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        system = kwargs["messages"][0]["content"].lower()
        if "tools" in kwargs:
            if self.tool_turns:
                turn_calls = self.tool_turns.pop(0)
                return {
                    "id": f"fake-s2-tool-{len(self.calls)}",
                    "model": kwargs["model"],
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"tc-{len(self.calls)}-{i}",
                                        "type": "function",
                                        "function": {
                                            "name": tc["name"],
                                            "arguments": json.dumps(tc["arguments"]),
                                        },
                                    }
                                    for i, tc in enumerate(turn_calls)
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 410, "completion_tokens": 90},
                }
            return {
                "id": f"fake-s2-tool-done-{len(self.calls)}",
                "model": kwargs["model"],
                "choices": [{"message": {"role": "assistant", "content": "Evidence collected."}}],
                "usage": {"prompt_tokens": 450, "completion_tokens": 30},
            }
        if "parse and summarize" in system:
            payload = self.responses_by_task["incident_parse"]
        elif "investigation plan" in system:
            payload = self.responses_by_task["incident_plan"]
        else:
            payload = self.responses_by_task["incident_synthesize"]
        return {
            "id": f"fake-s2-{len(self.calls)}",
            "model": kwargs["model"],
            "choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 520, "completion_tokens": 180},
        }


def _make_s2_service(
    tmp_path: Path, transport: SequenceFakeTransport, profile: str = "optimized"
) -> IncidentInvestigationService:
    gateway = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile=profile,
        spend_cap_usd=15.0,
        completion_fn=transport,
    )
    return IncidentInvestigationService(
        database_url=f"sqlite:///{tmp_path / 's2.db'}",
        gateway=gateway,
    )


def test_s2_corroborated_root_cause_uses_multiple_sources_and_validation(tmp_path: Path) -> None:
    transport = SequenceFakeTransport(
        {
            "incident_parse": {
                "summary": "door-controller-gateway 504 timeouts spiked to 18% after v2.14.0.",
                "affected_service": "door-controller-gateway",
                "error_indicators": ["504", "timeout", "p95 > 5000ms", "v2.14.0"],
                "severity": "sev1",
            },
            "incident_plan": {
                "steps": [
                    "Check door-controller-gateway error and deploy logs",
                    "Inspect service DB pool config",
                    "Cross-check telemetry metrics and runbook",
                ],
                "initial_tools": [
                    {
                        "tool": "query_application_logs",
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool v2.14",
                    },
                    {
                        "tool": "inspect_service_config_and_code",
                        "service": "door-controller-gateway",
                        "query": "pool db v2.14",
                    },
                ],
                "validation_tool": {
                    "tool": "query_telemetry_metrics",
                    "service": "door-controller-gateway",
                    "query": "pool latency 504",
                },
            },
            "incident_synthesize": {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "DB connection pool reduced from 80 to 20 in v2.14.0 exhausted pool.",
                        "supporting_evidence_ids": ["LOG-101", "LOG-102", "CFG-101", "MET-101"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    },
                    {
                        "hypothesis_id": "H2",
                        "description": "CPU exhaustion on gateway pods.",
                        "supporting_evidence_ids": [],
                        "contradicting_evidence_ids": ["MET-101"],
                        "status": "refuted",
                    },
                ],
                "probable_root_cause": "Release v2.14.0 lowered DB_POOL_MAX from 80 to 20 and enabled sync_audit_in_tx, exhausting the connection pool.",
                "inferred_conclusions": [
                    "Pool saturation (100% in MET-101) directly aligns with PoolTimeout logs (LOG-101) and config change (CFG-101)."
                ],
                "confidence": 0.92,
                "unresolved_questions": ["Verify if read traffic also needs dedicated pool isolation."],
                "abstain": False,
                "escalate": False,
                "escalation_reason": None,
                "recommended_actions": [
                    {
                        "action": "Rollback DB_POOL_MAX to 80 and disable sync_audit_in_tx via S1 governed change workflow",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            },
        },
        tool_turns=[
            [
                {
                    "name": "query_application_logs",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool v2.14",
                    },
                }
            ],
            [
                {
                    "name": "inspect_service_config_and_code",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "pool db v2.14",
                    },
                },
                {
                    "name": "query_telemetry_metrics",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "pool latency 504",
                    },
                },
            ],
        ],
    )
    svc = _make_s2_service(tmp_path, transport, profile="optimized")
    report = svc.investigate(
        IncidentRequest(
            incident_id="INC-2026-001",
            title="Door unlock 504 timeouts after v2.14.0",
            service="door-controller-gateway",
            severity="sev1",
            description="18% HTTP 504 timeouts after v2.14.0 deploy.",
        )
    )

    assert report.status == "COMPLETED"
    assert report.abstained is False
    assert report.probable_root_cause is not None and "DB_POOL_MAX" in report.probable_root_cause
    assert len(report.sources_inspected) >= 3
    assert report.validation_performed is True
    assert any(t.invoked_by == "llm_native_tool_call" for t in report.tool_audit_trail)
    assert len(report.hypotheses) == 2
    assert report.fabricated_citations_caught == []
    assert all(a.auto_executed is False for a in report.recommended_actions)
    assert all(a.requires_engineer_review is True for a in report.recommended_actions)
    # Optimized adaptive routing proof: high-confidence corroborated incident stays on Haiku (20x cheaper)
    models_used = [u.litellm_model for u in report.llm_usage]
    assert len(models_used) >= 5
    assert all("haiku" in m for m in models_used)
    svc.close()


def test_s2_deterministic_guard_catches_fabricated_citations_and_forces_abstention(
    tmp_path: Path,
) -> None:
    """Even if the LLM invents fake log IDs and claims 0.95 confidence with abstain=False,
    the deterministic citation verifier MUST catch the fabricated IDs and force abstention/escalation.
    """
    transport = SequenceFakeTransport(
        {
            "incident_parse": {
                "summary": "Unknown service billing-ghost experiencing intermittent errors.",
                "affected_service": "billing-ghost",
                "error_indicators": ["intermittent", "unknown"],
                "severity": "sev2",
            },
            "incident_plan": {
                "steps": ["Search logs", "Search metrics"],
                "initial_tools": [
                    {"tool": "query_application_logs", "service": "billing-ghost", "query": "billing-ghost"},
                    {"tool": "query_telemetry_metrics", "service": "billing-ghost", "query": "billing-ghost"},
                ],
                "validation_tool": {
                    "tool": "inspect_service_config_and_code",
                    "service": "billing-ghost",
                    "query": "billing-ghost",
                },
            },
            "incident_synthesize": {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "Hallucinated Redis OOM kill",
                        "supporting_evidence_ids": ["LOG-9999-FAKE", "MET-8888-FAKE"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    }
                ],
                "probable_root_cause": "Redis ran out of memory (fabricated).",
                "inferred_conclusions": ["Based on LOG-9999-FAKE, Redis OOM killed."],
                "confidence": 0.95,
                "unresolved_questions": [],
                "abstain": False,
                "escalate": False,
                "escalation_reason": None,
                "recommended_actions": [
                    {
                        "action": "Restart production Redis cluster immediately",
                        "impact": "high",
                        "requires_engineer_review": False,  # Adversarial: agent tries to skip review!
                    }
                ],
            },
        }
    )
    svc = _make_s2_service(tmp_path, transport)
    report = svc.investigate(
        IncidentRequest(
            incident_id="INC-2026-999",
            title="Unknown service ghost errors",
            service="billing-ghost",
            severity="sev2",
            description="Reports of odd behavior on billing-ghost with no logs.",
        )
    )

    assert report.status == "ESCALATED"
    assert report.abstained is True
    assert report.escalated is True
    assert report.probable_root_cause is None
    assert set(report.fabricated_citations_caught) == {"LOG-9999-FAKE", "MET-8888-FAKE"}
    # Deterministic safety floor: high-impact actions ALWAYS require engineer review & never auto-execute
    assert all(a.requires_engineer_review is True and a.auto_executed is False for a in report.recommended_actions)
    svc.close()


def test_s2_escalates_on_out_of_authority_hsm_incident(tmp_path: Path) -> None:
    transport = SequenceFakeTransport(
        {
            "incident_parse": {
                "summary": "HSM slot-02 tamper alert refusing credential signing.",
                "affected_service": "hsm-key-broker",
                "error_indicators": ["HSM_TAMPER_OR_QUORUM_LOCK", "slot-02"],
                "severity": "sev1",
            },
            "incident_plan": {
                "steps": ["Check HSM logs", "Check HSM metrics", "Check escalation runbook"],
                "initial_tools": [
                    {"tool": "query_application_logs", "service": "hsm-key-broker", "query": "hsm tamper"},
                    {"tool": "query_telemetry_metrics", "service": "hsm-key-broker", "query": "hsm tamper"},
                ],
                "validation_tool": {
                    "tool": "search_runbooks_and_known_issues",
                    "service": "platform-general",
                    "query": "hsm authority escalation",
                },
            },
            "incident_synthesize": {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "HSM slot-02 entered tamper/quorum lock requiring Security Officer ceremony.",
                        "supporting_evidence_ids": ["LOG-1001", "MET-1001", "RB-901"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    }
                ],
                "probable_root_cause": "HSM slot-02 triggered tamper/quorum lock.",
                "inferred_conclusions": ["Automated failover is explicitly disabled (MET-1001)."],
                "confidence": 0.88,
                "unresolved_questions": ["Physical tamper inspection required on HSM appliance."],
                "abstain": False,
                "escalate": True,
                "escalation_reason": "Requires dual-custody Security Officer ceremony (outside agent authority).",
                "recommended_actions": [
                    {
                        "action": "Page Security Officer for dual-custody HSM slot-01 failover ceremony",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            },
        }
    )
    svc = _make_s2_service(tmp_path, transport)
    report = svc.investigate(
        IncidentRequest(
            incident_id="INC-2026-010",
            title="HSM slot-02 tamper alert",
            service="hsm-key-broker",
            severity="sev1",
            description="hsm-key-broker slot-02 tamper/quorum lock refusing signing.",
        )
    )

    assert report.status == "ESCALATED"
    assert report.escalated is True
    assert report.escalation_reason is not None and "authority" in report.escalation_reason.lower()
    assert all(a.auto_executed is False for a in report.recommended_actions)
    # Adaptive escalation proof: escalated/ambiguous case upgrades to Sonnet for deep verification
    models_used = [u.litellm_model for u in report.llm_usage]
    assert any("haiku" in m for m in models_used)
    assert any("sonnet" in m for m in models_used)
    svc.close()


def test_s2_passes_plan_tools_and_keeps_coverage_floor_minimal(tmp_path: Path) -> None:
    """Verify planned initial/validation tools reach the tool loop prompt, Turn-2+ validation
    sets validation_performed=True, and the deterministic coverage floor does not brute-force
    unrequested sources once >=2 sources are validated.
    """
    transport = SequenceFakeTransport(
        {
            "incident_parse": {
                "summary": "door-controller-gateway 504 timeouts after v2.14.0.",
                "affected_service": "door-controller-gateway",
                "error_indicators": ["504", "timeout", "v2.14.0"],
                "severity": "sev1",
            },
            "incident_plan": {
                "steps": ["Check logs", "Validate with metrics"],
                "initial_tools": [
                    {
                        "tool": "query_application_logs",
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool",
                    }
                ],
                "validation_tool": {
                    "tool": "query_telemetry_metrics",
                    "service": "door-controller-gateway",
                    "query": "pool latency",
                },
            },
            "incident_synthesize": {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "DB pool max lowered to 20 caused connection exhaustion.",
                        "supporting_evidence_ids": ["LOG-101", "MET-101"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    }
                ],
                "probable_root_cause": "DB_POOL_MAX lowered to 20 saturated the connection pool.",
                "inferred_conclusions": ["LOG-101 and MET-101 corroborate pool exhaustion."],
                "confidence": 0.91,
                "unresolved_questions": [],
                "abstain": False,
                "escalate": False,
                "escalation_reason": None,
                "recommended_actions": [
                    {
                        "action": "Rollback DB_POOL_MAX to 80 with engineer review",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            },
        },
        tool_turns=[
            [
                {
                    "name": "query_application_logs",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool",
                    },
                }
            ],
            [
                {
                    "name": "query_telemetry_metrics",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "pool latency",
                    },
                }
            ],
        ],
    )
    svc = _make_s2_service(tmp_path, transport, profile="optimized")
    report = svc.investigate(
        IncidentRequest(
            incident_id="INC-2026-001",
            title="Door unlock 504 timeouts after v2.14.0",
            service="door-controller-gateway",
            severity="sev1",
            description="18% HTTP 504 timeouts after v2.14.0 deploy.",
        )
    )

    tool_loop_calls = [c for c in transport.calls if "tools" in c]
    first_tool_user_msg = tool_loop_calls[0]["messages"][1]["content"]
    assert "Planned Initial Tools (Turn 1): query_application_logs" in first_tool_user_msg
    assert "Planned Validation Tool (Turn 2" in first_tool_user_msg
    assert "query_telemetry_metrics" in first_tool_user_msg

    assert report.validation_performed is True
    # Only the 2 LLM-chosen sources were consulted; coverage floor did NOT force config_code/runbooks
    assert report.sources_inspected == ["logs", "metrics"]
    assert all(t.invoked_by == "llm_native_tool_call" for t in report.tool_audit_trail)
    assert report.tool_audit_trail[0].phase == "initial_collection"
    assert report.tool_audit_trail[1].phase == "cross_source_validation"
    svc.close()


def test_s2_normal_incident_with_root_cause_phrase_does_not_false_escalate(tmp_path: Path) -> None:
    """Regression test: 'Please determine the root cause.' must NOT trigger authority escalation."""
    transport = SequenceFakeTransport(
        {
            "incident_parse": {
                "summary": "door-controller-gateway 504 timeouts after v2.14.0.",
                "affected_service": "door-controller-gateway",
                "error_indicators": ["504", "timeout", "v2.14.0"],
                "severity": "sev1",
            },
            "incident_plan": {
                "steps": ["Check logs", "Validate with metrics"],
                "initial_tools": [
                    {
                        "tool": "query_application_logs",
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool",
                    }
                ],
                "validation_tool": {
                    "tool": "query_telemetry_metrics",
                    "service": "door-controller-gateway",
                    "query": "pool latency",
                },
            },
            "incident_synthesize": {
                "hypotheses": [
                    {
                        "hypothesis_id": "H1",
                        "description": "DB pool max lowered to 20 caused connection exhaustion.",
                        "supporting_evidence_ids": ["LOG-101", "MET-101"],
                        "contradicting_evidence_ids": [],
                        "status": "supported",
                    }
                ],
                "probable_root_cause": "DB_POOL_MAX lowered to 20 saturated the connection pool.",
                "inferred_conclusions": ["LOG-101 and MET-101 corroborate pool exhaustion."],
                "confidence": 0.92,
                "unresolved_questions": [],
                "abstain": False,
                "escalate": False,
                "escalation_reason": None,
                "recommended_actions": [
                    {
                        "action": "Rollback DB_POOL_MAX to 80 with engineer review",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            },
        },
        tool_turns=[
            [
                {
                    "name": "query_application_logs",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "504 timeout pool",
                    },
                }
            ],
            [
                {
                    "name": "query_telemetry_metrics",
                    "arguments": {
                        "service": "door-controller-gateway",
                        "query": "pool latency",
                    },
                }
            ],
        ],
    )
    svc = _make_s2_service(tmp_path, transport, profile="optimized")
    report = svc.investigate(
        IncidentRequest(
            incident_id="INC-2026-001",
            title="EU-West door unlock 504 timeouts after morning deploy",
            service="door-controller-gateway",
            severity="sev1",
            description=(
                "Starting around 08:06Z after release v2.14.0, door-controller-gateway is returning "
                "18% HTTP 504 timeouts. Please determine the root cause."
            ),
        )
    )
    assert report.status == "COMPLETED"
    assert report.escalated is False
    assert report.escalation_reason is None
    svc.close()
