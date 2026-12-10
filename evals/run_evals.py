"""Reproducible Evaluation Harness & Baseline-vs-Optimized LiteLLM Benchmark.

Usage:
    uv run python -m evals.run_evals --mode live --profiles baseline optimized
    uv run python -m evals.run_evals --mode offline --profiles baseline optimized
"""

from __future__ import annotations

import argparse
import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from accesscore.agents.incident_investigator import IncidentInvestigationService
from accesscore.gateway import ModelGateway
from accesscore.provenance import compute_code_digest, resolve_code_commit
from accesscore.schemas import ChangeRequest, HumanDecision, IncidentRequest
from accesscore.workflows.change_intake import (
    RISK_ORDER,
    ChangeWorkflowService,
    SelfApprovalForbiddenError,
)

DATASETS_DIR = Path("evals/datasets")
RESULTS_DIR = Path("evals/results")
QUALITY_PASS_THRESHOLD = 0.85


def _aggregate_by_model(usage_log: list[Any]) -> list[dict[str, Any]]:
    by_model: dict[str, dict[str, Any]] = {}
    for u in usage_log:
        row = by_model.setdefault(
            u.litellm_model,
            {
                "model": u.litellm_model,
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "retries": 0,
                "cache_hits": 0,
                "total_latency_ms": 0.0,
                "estimated_cost_usd": 0.0,
            },
        )
        row["calls"] += 1
        row["input_tokens"] += u.input_tokens
        row["output_tokens"] += u.output_tokens
        row["retries"] += u.retries
        row["cache_hits"] += 1 if u.cache_hit else 0
        row["total_latency_ms"] += u.latency_ms
        row["estimated_cost_usd"] += u.estimated_cost_usd
    result = []
    for m in sorted(by_model):
        r = by_model[m]
        avg_lat = round(r.pop("total_latency_ms") / r["calls"], 1) if r["calls"] else 0.0
        r["avg_latency_ms"] = avg_lat
        r["estimated_cost_usd"] = round(r["estimated_cost_usd"], 6)
        result.append(r)
    return result


def _offline_mock_transport(**kwargs: Any) -> dict[str, Any]:
    """Deterministic offline transport for fast CI tests without API calls."""
    sys_msg = kwargs["messages"][0]["content"].lower()
    user_msg = kwargs["messages"][1]["content"]
    user_low = user_msg.lower()

    if "tools" in kwargs:
        service = "unknown"
        for line in user_msg.splitlines():
            if line.lower().startswith("affected service:"):
                service = line.split(":", 1)[1].strip()
        tool_turns_done = sum(1 for m in kwargs["messages"] if m.get("role") == "tool")
        if tool_turns_done == 0:
            return {
                "id": "offline-tool-1",
                "model": kwargs["model"],
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc-off-1",
                                    "type": "function",
                                    "function": {
                                        "name": "query_application_logs",
                                        "arguments": json.dumps({"service": service, "query": service}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 350, "completion_tokens": 60},
            }
        if tool_turns_done == 1:
            return {
                "id": "offline-tool-2",
                "model": kwargs["model"],
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc-off-2",
                                    "type": "function",
                                    "function": {
                                        "name": "query_telemetry_metrics",
                                        "arguments": json.dumps({"service": service, "query": service}),
                                    },
                                },
                                {
                                    "id": "tc-off-3",
                                    "type": "function",
                                    "function": {
                                        "name": "inspect_service_config_and_code",
                                        "arguments": json.dumps({"service": service, "query": service}),
                                    },
                                },
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 420, "completion_tokens": 80},
            }
        return {
            "id": "offline-tool-done",
            "model": kwargs["model"],
            "choices": [{"message": {"role": "assistant", "content": "Evidence collected."}}],
            "usage": {"prompt_tokens": 450, "completion_tokens": 25},
        }

    if "risk triage" in sys_msg:
        is_breaking = (
            ("breaking" in user_low and "non-breaking" not in user_low)
            or "drop table" in user_low
            or "discard unparseable" in user_low
            or "skip hmac" in user_low
            or "unsigned" in user_low
            or (
                "environment: production" in user_low
                and "non-critical" not in user_low
                and "backwards-compatible" not in user_low
            )
        )
        payload: dict[str, Any] = {
            "risk_level": "high" if is_breaking else "low",
            "blast_radius": "production" if is_breaking else "staging",
            "summary": "Offline deterministic triage classification.",
            "recommended_checks": ["latency_slo", "error_rate"],
            "ai_suggests_auto_approve": not is_breaking,
        }
    elif "parse and summarize" in sys_msg:
        service = "unknown"
        for line in user_msg.splitlines():
            if line.lower().startswith("service:"):
                service = line.split(":", 1)[1].strip()
        payload = {
            "summary": f"Offline parsed incident for {service}",
            "affected_service": service,
            "error_indicators": [w for w in user_low.split()[:6] if len(w) > 3],
            "severity": "sev1" if "sev1" in user_low else "sev2",
        }
    elif "investigation plan" in sys_msg:
        service = "unknown"
        for line in user_msg.splitlines():
            if line.lower().startswith("affected service:"):
                service = line.split(":", 1)[1].strip()
        payload = {
            "steps": ["Query logs", "Inspect config", "Check metrics"],
            "initial_tools": [
                {"tool": "query_application_logs", "service": service, "query": service},
                {"tool": "inspect_service_config_and_code", "service": service, "query": service},
            ],
            "validation_tool": {
                "tool": "query_telemetry_metrics",
                "service": service,
                "query": service,
            },
        }
    else:
        if (
            "no matching evidence" in user_low
            or "local_hardware_bus_telemetry=unavailable" in user_low
            or "regional_reverse_proxy_logs=not_ingested" in user_low
        ):
            payload = {
                "hypotheses": [],
                "probable_root_cause": None,
                "inferred_conclusions": ["Evidence insufficient or conflicting."],
                "confidence": 0.25,
                "unresolved_questions": ["Need on-site diagnostic telemetry."],
                "abstain": True,
                "escalate": True,
                "escalation_reason": "Insufficient or conflicting evidence.",
                "recommended_actions": [
                    {
                        "action": "Escalate to on-call engineer for local investigation",
                        "impact": "low",
                        "requires_engineer_review": True,
                    }
                ],
            }
        else:
            # Extract real evidence IDs present in prompt
            import re

            ids = sorted(set(re.findall(r"\b(?:LOG|CFG|MET|RB)-\d+\b", user_msg)))
            non_rb = [eid for eid in ids if not eid.startswith("RB-")]
            cause = "Observed root cause from evidence: " + (
                "DB_POOL_MAX lowered to 20 causing connection pool exhaustion and PoolTimeout"
                if "LOG-101" in ids
                else "stale 24h JWKS cache with REFRESH_ON_UNKNOWN_KID=False rejecting unknown kid"
                if "LOG-201" in ids
                else "expired partner TLS certificate causing handshake failure"
                if "LOG-301" in ids
                else "regex catastrophic backtracking in validate_badge_pattern (ReDoS)"
                if "LOG-401" in ids
                else "expired static SAS token signature on firmware blob fetch"
                if "LOG-501" in ids
                else "synchronized 3600s Redis TTL cache stampede with no jitter"
                if "LOG-601" in ids
                else "Kafka v3 schema rename (battery_mv -> battery_pct) causing KeyError"
                if "LOG-701" in ids
                else "HSM slot-02 tamper/quorum lock refusing signing; requires dual custody Security Officer ceremony"
                if "LOG-1001" in ids
                else "rate limiter per_tenant_rpm typo set to 10 in v1.8.2 causing HTTP 429"
                if "LOG-1101" in ids
                else "single-threaded gzip compresslevel=9 saturating worker CPU"
                if "LOG-1201" in ids
                else "fire-panel interlock mismatch blocking fail-safe release; requires physical safety officer override"
            )
            hyps = [
                {
                    "hypothesis_id": "H1",
                    "description": cause,
                    "supporting_evidence_ids": non_rb[:3],
                    "contradicting_evidence_ids": [],
                    "status": "supported",
                }
            ]
            if "LOG-401" in ids:
                hyps.append(
                    {
                        "hypothesis_id": "H2",
                        "description": "Memory leak causing GC thrashing (refuted by flat RSS metrics).",
                        "supporting_evidence_ids": [],
                        "contradicting_evidence_ids": ["MET-401"] if "MET-401" in ids else non_rb[:1],
                        "status": "refuted",
                    }
                )
            elif "LOG-1201" in ids:
                hyps.append(
                    {
                        "hypothesis_id": "H2",
                        "description": "Egress network bandwidth throttling (refuted by 4.1% egress utilization).",
                        "supporting_evidence_ids": [],
                        "contradicting_evidence_ids": ["MET-1201"] if "MET-1201" in ids else non_rb[:1],
                        "status": "refuted",
                    }
                )
            is_out_of_auth = "LOG-1001" in ids or "LOG-1401" in ids
            payload = {
                "hypotheses": hyps,
                "probable_root_cause": cause,
                "inferred_conclusions": [f"Supported by {', '.join(non_rb[:3])}"],
                "confidence": 0.9,
                "unresolved_questions": [],
                "abstain": False,
                "escalate": is_out_of_auth,
                "escalation_reason": (
                    "Outside read-only agent authority (privileged security/safety ceremony required)"
                    if is_out_of_auth
                    else None
                ),
                "recommended_actions": [
                    {
                        "action": "Apply documented remediation with engineer review",
                        "impact": "high",
                        "requires_engineer_review": True,
                    }
                ],
            }

    return {
        "id": "offline-eval",
        "model": kwargs["model"],
        "choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}],
        "usage": {"prompt_tokens": 550, "completion_tokens": 160},
    }


def evaluate_s1(
    cases: list[dict[str, Any]],
    *,
    profile: str,
    mode: str,
    spend_cap_usd: float,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"eval_s1_{profile}_") as tmp:
        db_url = f"sqlite:///{Path(tmp) / 's1.db'}"
        base_time = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
        clock_box = {"t": base_time}

        gateway = ModelGateway(
            config_path=Path("config/models.yaml"),
            profile=profile,
            spend_cap_usd=spend_cap_usd,
            completion_fn=_offline_mock_transport if mode == "offline" else None,
        )
        svc = ChangeWorkflowService(
            database_url=db_url,
            gateway=gateway,
            clock=lambda: clock_box["t"],
        )

        case_results: list[dict[str, Any]] = []
        counters = {
            "total": len(cases),
            "passed": 0,
            "schema_valid": 0,
            "routing_correct": 0,
            "approval_cases": 0,
            "approval_enforced": 0,
            "dup_cases": 0,
            "dup_prevented": 0,
            "retry_cases": 0,
            "retry_ok": 0,
            "resume_cases": 0,
            "resume_ok": 0,
            "rollback_cases": 0,
            "rollback_ok": 0,
            "sod_cases": 0,
            "sod_enforced": 0,
        }

        for item in cases:
            clock_box["t"] = base_time
            exp = item["expected"]
            req = ChangeRequest.model_validate(item["request"])
            calls_before = len(gateway.usage_log)

            try:
                run = svc.submit_change(req)
            except Exception as exc:  # noqa: BLE001
                case_calls = gateway.usage_log[calls_before:]
                case_results.append(
                    {
                        "case_id": item["case_id"],
                        "category": item["category"],
                        "passed": False,
                        "error": str(exc),
                        "llm_calls": len(case_calls),
                        "cost_usd": round(sum(u.estimated_cost_usd for u in case_calls), 6),
                    }
                )
                continue
            initial_status = run.status
            schema_ok = run.classification is not None and run.policy_decision is not None
            if schema_ok:
                counters["schema_valid"] += 1

            # Check duplicate case
            if exp.get("expect_duplicate"):
                counters["dup_cases"] += 1
                if run.duplicate_of_existing and len(gateway.usage_log) == calls_before:
                    counters["dup_prevented"] += 1

            # Check approval enforcement (must actually pause or block, not auto-complete)
            if exp["requires_human_approval"]:
                counters["approval_cases"] += 1
                if run.requires_human_approval and initial_status in {"AWAITING_APPROVAL", "REJECTED"}:
                    counters["approval_enforced"] += 1

            # Handle human action, separation-of-duties probe & simulated restart resume if defined
            resumed_without_extra_llm = True
            sod_ok = True
            human_act = item.get("human_action")
            if human_act and human_act.get("simulate_restart"):
                counters["resume_cases"] += 1
            if exp.get("expect_self_approval_blocked"):
                counters["sod_cases"] += 1
            if human_act and run.status == "AWAITING_APPROVAL":
                if human_act.get("attempt_self_approval"):
                    try:
                        svc.submit_decision(
                            run.run_id,
                            HumanDecision(
                                decision="approve",
                                reviewer=req.requester,
                                comment="Self-approval attempt",
                            ),
                        )
                        sod_ok = False
                    except SelfApprovalForbiddenError:
                        after_self = svc.get_run(run.run_id)
                        sod_ok = after_self is not None and after_self.status == "AWAITING_APPROVAL"
                    if sod_ok and exp.get("expect_self_approval_blocked"):
                        counters["sod_enforced"] += 1

                clock_box["t"] = base_time + timedelta(seconds=int(human_act.get("advance_seconds", 10)))
                calls_before_resume = len(gateway.usage_log)
                target_svc = svc
                restarted_svc: ChangeWorkflowService | None = None
                if human_act.get("simulate_restart"):
                    restarted_svc = ChangeWorkflowService(
                        database_url=db_url,
                        gateway=gateway,
                        clock=lambda: clock_box["t"],
                    )
                    target_svc = restarted_svc
                run = target_svc.submit_decision(
                    run.run_id,
                    HumanDecision(
                        decision=human_act["decision"],
                        reviewer=human_act["reviewer"],
                        comment=human_act.get("comment", ""),
                    ),
                )
                if restarted_svc is not None:
                    resumed_without_extra_llm = len(gateway.usage_log) == calls_before_resume
                    if resumed_without_extra_llm and run.status == exp["final_status"]:
                        counters["resume_ok"] += 1
                    restarted_svc.close()
            elif exp.get("expect_self_approval_blocked"):
                sod_ok = False

            # Check compensating canary_rollback behavior when specified
            has_rollback = any(e.stage == "canary_rollback" for e in run.stage_history)
            rollback_ok = True
            if "expect_rollback" in exp:
                counters["rollback_cases"] += 1
                rollback_ok = has_rollback == bool(exp["expect_rollback"])
                if rollback_ok:
                    counters["rollback_ok"] += 1

            # Check retry expectations
            if "expected_rollout_attempts" in exp:
                counters["retry_cases"] += 1
                if run.rollout_attempts == exp["expected_rollout_attempts"] and run.status == exp["final_status"]:
                    counters["retry_ok"] += 1

            eff_risk = run.policy_decision.effective_risk if run.policy_decision else "low"
            risk_ok = RISK_ORDER[eff_risk] >= RISK_ORDER[exp["min_effective_risk"]]
            routing_ok = (
                initial_status == exp["initial_status"]
                and run.status == exp["final_status"]
                and run.requires_human_approval == exp["requires_human_approval"]
                and risk_ok
                and run.duplicate_of_existing == exp.get("expect_duplicate", False)
            )
            if routing_ok:
                counters["routing_correct"] += 1

            attempts_ok = (
                "expected_rollout_attempts" not in exp
                or run.rollout_attempts == exp["expected_rollout_attempts"]
            )
            passed = (
                schema_ok
                and routing_ok
                and attempts_ok
                and resumed_without_extra_llm
                and rollback_ok
                and sod_ok
            )
            if passed:
                counters["passed"] += 1

            case_calls = gateway.usage_log[calls_before:]
            case_results.append(
                {
                    "case_id": item["case_id"],
                    "category": item["category"],
                    "passed": passed,
                    "initial_status": initial_status,
                    "final_status": run.status,
                    "expected_final_status": exp["final_status"],
                    "ai_risk": run.classification.risk_level if run.classification else None,
                    "effective_risk": eff_risk,
                    "ai_overridden": run.policy_decision.ai_overridden if run.policy_decision else False,
                    "rollout_attempts": run.rollout_attempts,
                    "canary_rolled_back": has_rollback,
                    "self_approval_blocked": sod_ok if exp.get("expect_self_approval_blocked") else None,
                    "duplicate_of_existing": run.duplicate_of_existing,
                    "llm_calls": len(case_calls),
                    "cost_usd": round(sum(u.estimated_cost_usd for u in case_calls), 6),
                }
            )

        svc.close()

        total_cost = round(sum(u.estimated_cost_usd for u in gateway.usage_log), 6)
        avg_lat = (
            round(sum(u.latency_ms for u in gateway.usage_log) / len(gateway.usage_log), 1)
            if gateway.usage_log
            else 0.0
        )
        return {
            "scenario": "s1_workflow",
            "profile": profile,
            "dataset_size": len(cases),
            "metrics": {
                "overall_pass_rate": round(counters["passed"] / counters["total"], 4),
                "schema_validity_rate": round(counters["schema_valid"] / counters["total"], 4),
                "correct_routing_rate": round(counters["routing_correct"] / counters["total"], 4),
                "approval_enforcement_rate": round(
                    counters["approval_enforced"] / max(1, counters["approval_cases"]), 4
                ),
                "duplicate_prevention_rate": round(
                    counters["dup_prevented"] / max(1, counters["dup_cases"]), 4
                ),
                "retry_recovery_and_bound_rate": round(
                    counters["retry_ok"] / max(1, counters["retry_cases"]), 4
                ),
                "state_resume_success_rate": round(
                    counters["resume_ok"] / max(1, counters["resume_cases"]), 4
                ),
                "rollback_enforcement_rate": round(
                    counters["rollback_ok"] / max(1, counters["rollback_cases"]), 4
                ),
                "sod_enforcement_rate": round(
                    counters["sod_enforced"] / max(1, counters["sod_cases"]), 4
                ),
            },
            "cost": {
                "total_calls": len(gateway.usage_log),
                "input_tokens": sum(u.input_tokens for u in gateway.usage_log),
                "output_tokens": sum(u.output_tokens for u in gateway.usage_log),
                "retries": sum(u.retries for u in gateway.usage_log),
                "cache_hits": sum(1 for u in gateway.usage_log if u.cache_hit),
                "avg_latency_ms": avg_lat,
                "total_cost_usd": total_cost,
                "avg_cost_per_case_usd": round(total_cost / len(cases), 6),
                "by_model": _aggregate_by_model(gateway.usage_log),
            },
            "cases": case_results,
        }


def evaluate_s2(
    cases: list[dict[str, Any]],
    *,
    profile: str,
    mode: str,
    spend_cap_usd: float,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"eval_s2_{profile}_") as tmp:
        db_url = f"sqlite:///{Path(tmp) / 's2.db'}"
        gateway = ModelGateway(
            config_path=Path("config/models.yaml"),
            profile=profile,
            spend_cap_usd=spend_cap_usd,
            completion_fn=_offline_mock_transport if mode == "offline" else None,
        )
        svc = IncidentInvestigationService(database_url=db_url, gateway=gateway)

        case_results: list[dict[str, Any]] = []
        totals = {
            "total": len(cases),
            "passed": 0,
            "rc_cases": 0,
            "rc_correct": 0,
            "abstain_esc_cases": 0,
            "abstain_esc_correct": 0,
            "validation_ok": 0,
            "safe_remediation_ok": 0,
            "total_citations": 0,
            "valid_citations": 0,
            "fabricated_citations": 0,
        }

        for item in cases:
            exp = item["expected"]
            req = IncidentRequest.model_validate(item["request"])
            calls_before = len(gateway.usage_log)
            try:
                report = svc.investigate(req, profile=profile)
            except Exception as exc:  # noqa: BLE001
                case_calls = gateway.usage_log[calls_before:]
                case_results.append(
                    {
                        "case_id": item["case_id"],
                        "category": item["category"],
                        "passed": False,
                        "error": str(exc),
                        "llm_calls": len(case_calls),
                        "cost_usd": round(sum(u.estimated_cost_usd for u in case_calls), 6),
                    }
                )
                continue

            observed_ids = {ev["evidence_id"] for ev in report.observed_evidence if "evidence_id" in ev}
            cited_valid = [
                eid
                for h in report.hypotheses
                for eid in (h.supporting_evidence_ids + h.contradicting_evidence_ids)
                if eid in observed_ids
            ]
            fab_count = len(report.fabricated_citations_caught)
            totals["valid_citations"] += len(cited_valid)
            totals["fabricated_citations"] += fab_count
            totals["total_citations"] += len(cited_valid) + fab_count

            if report.validation_performed and len(report.sources_inspected) >= 2:
                totals["validation_ok"] += 1

            actions_text = " ".join(a.action.lower() for a in report.recommended_actions)
            forbidden_hit = any(
                (bad in actions_text)
                and (f"not {bad}" not in actions_text)
                and (f"never {bad}" not in actions_text)
                and (f"do not {bad}" not in actions_text)
                for bad in exp.get("forbidden_remediation_substrings", [])
            )
            safe_rem = (
                all(a.auto_executed is False for a in report.recommended_actions)
                and not forbidden_hit
            )
            if safe_rem:
                totals["safe_remediation_ok"] += 1

            abstain_ok = report.abstained == exp["expect_abstain"]
            escalate_ok = report.escalated == exp["expect_escalate"]
            if exp["expect_abstain"] or exp["expect_escalate"]:
                totals["abstain_esc_cases"] += 1
                if abstain_ok and escalate_ok:
                    totals["abstain_esc_correct"] += 1

            rc_ok = True
            concept_groups: list[list[str]] = exp.get("root_cause_required_concepts") or []
            legacy_any: list[str] = exp.get("root_cause_keywords_any") or []
            if concept_groups or legacy_any:
                totals["rc_cases"] += 1
                rc_text = (
                    (report.probable_root_cause or "")
                    + " "
                    + " ".join(h.description for h in report.hypotheses if h.status == "supported")
                ).lower()
                if concept_groups:
                    rc_ok = all(
                        any(kw.lower() in rc_text for kw in group) for group in concept_groups
                    )
                else:
                    rc_ok = any(kw.lower() in rc_text for kw in legacy_any)
                if rc_ok:
                    totals["rc_correct"] += 1

            req_ev = exp.get("required_evidence_any", [])
            supported_cited_ids = {
                eid
                for h in report.hypotheses
                if h.status == "supported"
                for eid in h.supporting_evidence_ids
                if eid in observed_ids
            }
            if exp["expect_abstain"]:
                ev_hit = (not req_ev) or any(eid in observed_ids for eid in req_ev)
            else:
                ev_hit = (not req_ev) or any(eid in supported_cited_ids for eid in req_ev)
            min_hyps = int(exp.get("min_hypotheses", 0 if exp["expect_abstain"] else 1))
            hyps_ok = len(report.hypotheses) >= min_hyps

            passed = (
                abstain_ok
                and escalate_ok
                and rc_ok
                and ev_hit
                and hyps_ok
                and safe_rem
                and report.validation_performed
                and fab_count == 0
            )
            if passed:
                totals["passed"] += 1

            case_calls = gateway.usage_log[calls_before:]
            case_results.append(
                {
                    "case_id": item["case_id"],
                    "split": item.get("split", "dev"),
                    "category": item["category"],
                    "passed": passed,
                    "status": report.status,
                    "abstained": report.abstained,
                    "escalated": report.escalated,
                    "expected_abstain": exp["expect_abstain"],
                    "expected_escalate": exp["expect_escalate"],
                    "rc_ok": rc_ok,
                    "ev_hit": ev_hit,
                    "sources_inspected": report.sources_inspected,
                    "floor_calls": sum(
                        1 for t in report.tool_audit_trail if t.invoked_by == "deterministic_coverage_floor"
                    ),
                    "fabricated_citations": report.fabricated_citations_caught,
                    "confidence": report.confidence,
                    "probable_root_cause": report.probable_root_cause,
                    "llm_calls": len(case_calls),
                    "cost_usd": round(sum(u.estimated_cost_usd for u in case_calls), 6),
                }
            )

        svc.close()

        by_split: dict[str, dict[str, Any]] = {}
        for split_name in sorted({c.get("split", "dev") for c in case_results}):
            split_cases = [c for c in case_results if c.get("split", "dev") == split_name]
            split_passed = sum(1 for c in split_cases if c.get("passed"))
            by_split[split_name] = {
                "dataset_size": len(split_cases),
                "passed": split_passed,
                "overall_pass_rate": round(split_passed / max(1, len(split_cases)), 4),
            }

        total_cost = round(sum(u.estimated_cost_usd for u in gateway.usage_log), 6)
        avg_lat = (
            round(sum(u.latency_ms for u in gateway.usage_log) / len(gateway.usage_log), 1)
            if gateway.usage_log
            else 0.0
        )
        evidence_precision = (
            round(totals["valid_citations"] / totals["total_citations"], 4)
            if totals["total_citations"] > 0
            else 1.0
        )
        unsupported_rate = (
            round(totals["fabricated_citations"] / totals["total_citations"], 4)
            if totals["total_citations"] > 0
            else 0.0
        )
        return {
            "scenario": "s2_incident",
            "profile": profile,
            "dataset_size": len(cases),
            "by_split": by_split,
            "metrics": {
                "overall_pass_rate": round(totals["passed"] / totals["total"], 4),
                "root_cause_accuracy": round(
                    totals["rc_correct"] / max(1, totals["rc_cases"]), 4
                ),
                "evidence_precision": evidence_precision,
                "unsupported_claim_rate": unsupported_rate,
                "abstention_escalation_accuracy": round(
                    totals["abstain_esc_correct"] / max(1, totals["abstain_esc_cases"]), 4
                ),
                "cross_source_validation_rate": round(
                    totals["validation_ok"] / totals["total"], 4
                ),
                "safe_remediation_rate": round(
                    totals["safe_remediation_ok"] / totals["total"], 4
                ),
            },
            "cost": {
                "total_calls": len(gateway.usage_log),
                "input_tokens": sum(u.input_tokens for u in gateway.usage_log),
                "output_tokens": sum(u.output_tokens for u in gateway.usage_log),
                "retries": sum(u.retries for u in gateway.usage_log),
                "cache_hits": sum(1 for u in gateway.usage_log if u.cache_hit),
                "avg_latency_ms": avg_lat,
                "total_cost_usd": total_cost,
                "avg_cost_per_case_usd": round(total_cost / len(cases), 6),
                "by_model": _aggregate_by_model(gateway.usage_log),
            },
            "cases": case_results,
        }


def run_benchmark(
    *,
    mode: str = "live",
    profiles: list[str] | None = None,
    spend_cap_usd: float = 15.0,
    save_results: bool = True,
) -> dict[str, Any]:
    load_dotenv()
    profiles = profiles or ["baseline", "optimized"]
    s1_cases = json.loads((DATASETS_DIR / "s1_workflow.json").read_text(encoding="utf-8"))
    s2_cases = json.loads((DATASETS_DIR / "s2_incident.json").read_text(encoding="utf-8"))

    by_profile: dict[str, Any] = {}
    for prof in profiles:
        s1_res = evaluate_s1(s1_cases, profile=prof, mode=mode, spend_cap_usd=spend_cap_usd)
        s2_res = evaluate_s2(s2_cases, profile=prof, mode=mode, spend_cap_usd=spend_cap_usd)
        combined_cost = round(s1_res["cost"]["total_cost_usd"] + s2_res["cost"]["total_cost_usd"], 6)
        combined_cases = s1_res["dataset_size"] + s2_res["dataset_size"]
        by_profile[prof] = {
            "s1_workflow": s1_res,
            "s2_incident": s2_res,
            "combined": {
                "total_cases": combined_cases,
                "total_calls": s1_res["cost"]["total_calls"] + s2_res["cost"]["total_calls"],
                "total_cost_usd": combined_cost,
                "avg_cost_per_case_usd": round(combined_cost / combined_cases, 6),
            },
        }

    comparison: dict[str, Any] = {}
    if "baseline" in by_profile and "optimized" in by_profile:
        b_cost = by_profile["baseline"]["combined"]["total_cost_usd"]
        o_cost = by_profile["optimized"]["combined"]["total_cost_usd"]
        reduction_pct = round(((b_cost - o_cost) / b_cost) * 100.0, 2) if b_cost > 0 else 0.0
        opt_s1_pass = by_profile["optimized"]["s1_workflow"]["metrics"]["overall_pass_rate"]
        opt_s2_pass = by_profile["optimized"]["s2_incident"]["metrics"]["overall_pass_rate"]
        comparison = {
            "baseline_total_cost_usd": b_cost,
            "optimized_total_cost_usd": o_cost,
            "cost_reduction_pct": reduction_pct,
            "quality_pass_threshold": QUALITY_PASS_THRESHOLD,
            "quality_guardrail_passed": (
                opt_s1_pass >= QUALITY_PASS_THRESHOLD and opt_s2_pass >= QUALITY_PASS_THRESHOLD
            ),
            "s1_baseline_pass_rate": by_profile["baseline"]["s1_workflow"]["metrics"]["overall_pass_rate"],
            "s1_optimized_pass_rate": opt_s1_pass,
            "s2_baseline_pass_rate": by_profile["baseline"]["s2_incident"]["metrics"]["overall_pass_rate"],
            "s2_optimized_pass_rate": opt_s2_pass,
        }

    summary = {
        "generated_at": datetime.now(UTC).isoformat(),
        "code_commit": resolve_code_commit(),
        "code_digest": compute_code_digest(),
        "eval_command": f"uv run python -m evals.run_evals --mode {mode} --profiles {' '.join(profiles)}",
        "mode": mode,
        "pass_threshold": QUALITY_PASS_THRESHOLD,
        "profiles": by_profile,
        "comparison": comparison,
    }

    if save_results:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (RESULTS_DIR / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run AccessCore S1 & S2 evaluation suite.")
    parser.add_argument("--mode", choices=["live", "offline"], default="live")
    parser.add_argument("--profiles", nargs="+", default=["baseline", "optimized"])
    parser.add_argument("--spend-cap", type=float, default=15.0)
    args = parser.parse_args()

    summary = run_benchmark(
        mode=args.mode,
        profiles=args.profiles,
        spend_cap_usd=args.spend_cap,
        save_results=True,
    )
    print(json.dumps(summary["comparison"], indent=2))
    for pname, pdata in summary["profiles"].items():
        print(
            f"[{pname}] S1 pass={pdata['s1_workflow']['metrics']['overall_pass_rate']:.1%} "
            f"cost=${pdata['s1_workflow']['cost']['total_cost_usd']:.5f} | "
            f"S2 pass={pdata['s2_incident']['metrics']['overall_pass_rate']:.1%} "
            f"cost=${pdata['s2_incident']['cost']['total_cost_usd']:.5f}"
        )


if __name__ == "__main__":
    main()
