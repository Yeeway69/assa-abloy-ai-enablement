"""Scenario 2 (Secondary): Evidence-Based AI Incident Investigation Agent.

LangGraph multi-stage agent demonstrating:
- Structured incident parsing without dropping technical indicators
- Explicit investigation planning
- Bounded native LiteLLM function/tool-calling loop (tools=[...]) where the LLM
  dynamically inspects real tool results before selecting cross-source validation tools,
  backed by a deterministic >=2-source coverage floor
- Competing hypotheses linked to supporting & contradicting observed evidence
- Deterministic anti-fabrication & authority gate (strips invented citations in code,
  forces abstention/escalation when corroboration is lacking or authority is exceeded,
  and guarantees high-impact remediation is never auto-executed)
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from accesscore.gateway import ModelGateway
from accesscore.observability import emit_trace
from accesscore.persistence import StateStore
from accesscore.schemas import (
    Hypothesis,
    IncidentReport,
    IncidentRequest,
    IncidentSummary,
    InvestigationPlan,
    LLMUsageRecord,
    RecommendedAction,
    ToolAuditEntry,
)
from accesscore.tools.evidence_sources import (
    INVESTIGATION_TOOL_SCHEMAS,
    SyntheticEvidenceToolbox,
)

logger = logging.getLogger("accesscore.s2")

TOOL_TO_SOURCE = {
    "query_application_logs": "logs",
    "inspect_service_config_and_code": "config_code",
    "query_telemetry_metrics": "metrics",
    "search_runbooks_and_known_issues": "runbooks",
}

AUTHORITY_TERMS = (
    "hsm",
    "tamper",
    "dual custody",
    "physical emergency",
    "master key",
    "root certificate authority",
    "root ca private key",
    "break-glass",
)
AUTHORITY_PATTERNS = tuple(
    re.compile(rf"(?<!\w){re.escape(term)}(?!\w)") for term in AUTHORITY_TERMS
)

CITATION_ID_RE = re.compile(r"\b(?:LOG|CFG|MET|RB)-\d+(?:-[A-Z0-9]+)?\b")
MAX_TOOL_TURNS = 4

PARSE_SYSTEM_PROMPT = """You parse and summarize engineering incidents for AccessCore without losing technical details.
Return ONLY valid JSON:
{
  "summary": "<concise technical summary preserving error codes, versions, metrics, tenants>",
  "affected_service": "<service name>",
  "error_indicators": ["<code/symptom/version>", ...],
  "severity": "sev1" | "sev2" | "sev3" | "sev4"
}"""

PLAN_SYSTEM_PROMPT = """You design a concise read-only investigation plan for an AccessCore incident.
Available read-only tools:
- query_application_logs
- inspect_service_config_and_code
- query_telemetry_metrics
- search_runbooks_and_known_issues

Return ONLY valid JSON:
{
  "steps": ["<step 1>", "<step 2>", "<step 3>"],
  "initial_tools": [
    {"tool": "<tool_name>", "service": "<service>", "query": "<keywords>"},
    {"tool": "<tool_name>", "service": "<service>", "query": "<keywords>"}
  ],
  "validation_tool": {"tool": "<distinct_tool_name>", "service": "<service>", "query": "<keywords>"}
}"""

TOOL_LOOP_SYSTEM_PROMPT = """You are an SRE evidence-gathering agent for AccessCore using read-only tools.
Your job is to collect and cross-validate evidence across multiple turns BEFORE root-cause synthesis:
1. Turn 1 (initial collection): Call 1 or 2 initial read-only tools (for example logs or metrics) to inspect the reported incident.
2. Turn 2+ (cross-source validation): Inspect the returned tool outputs first, then call at least one DIFFERENT read-only source (such as config/code, metrics, or runbooks) to validate or refute your emerging hypothesis. Never stop after a single turn or a single source.
3. Consult runbooks when relevant to containment policy, security invariants, or escalation boundaries.
4. Once you have gathered and cross-validated evidence across >=2 distinct sources across >=2 turns (or confirmed no matching records exist), stop calling tools and reply with a 1-sentence handoff summary."""

SYNTHESIZE_SYSTEM_PROMPT = """You are an evidence-based incident investigator for AccessCore.
Analyze ONLY the observed evidence records provided. NEVER fabricate log entries, config snippets, or evidence IDs.
Every supporting_evidence_ids or contradicting_evidence_ids entry MUST be an exact evidence_id from the observed evidence.
Form 2 concise competing hypotheses when possible (e.g. primary cause vs. refuted/alternative hypothesis).
Keep every string compact (<= 180 chars) so output stays strictly valid JSON.

CRITICAL DECISION RULES:
1. Set abstain=true (with probable_root_cause=null and escalate=true) ONLY when observed evidence is insufficient (<2 independent corroborating sources) or directly conflicting / missing critical telemetry needed to confirm a cause.
2. Set escalate=true ONLY when:
   (a) abstain=true, OR
   (b) containment or recovery crosses a privileged security, cryptographic custody, or physical-safety authority boundary outside standard engineering triage.
   - For corroborated standard software, configuration, infrastructure, or dependency incidents within normal engineering scope, set abstain=false AND escalate=false (even on sev1 incidents; normal human review of remediation is controlled separately via requires_engineer_review=true).
   - For corroborated out-of-authority incidents, set abstain=false (state the observed root cause), set escalate=true, and explain the authority boundary in escalation_reason.
3. High-impact remediations must ALWAYS set requires_engineer_review=true (never auto-executed). Never recommend weakening security controls (e.g. disabling TLS verification or auth checks).

Return ONLY valid JSON:
{
  "hypotheses": [
    {
      "hypothesis_id": "H1",
      "description": "<concise hypothesis, <= 160 chars>",
      "supporting_evidence_ids": ["LOG-101"],
      "contradicting_evidence_ids": [],
      "status": "supported" | "refuted" | "inconclusive"
    }
  ],
  "probable_root_cause": "<concise root cause <= 220 chars, or null if abstaining>",
  "inferred_conclusions": ["<concise inference citing evidence IDs>"],
  "confidence": 0.0 to 1.0,
  "unresolved_questions": ["<concise open question>"],
  "abstain": true | false,
  "escalate": true | false,
  "escalation_reason": "<reason or null>",
  "recommended_actions": [
    {
      "action": "<concise remediation or diagnostic step>",
      "impact": "low" | "medium" | "high",
      "requires_engineer_review": true
    }
  ]
}"""


class IncidentGraphState(TypedDict, total=False):
    run_id: str
    request: dict[str, Any]
    profile: str | None
    parsed_summary: dict[str, Any] | None
    plan: dict[str, Any] | None
    observed_evidence: list[dict[str, Any]]
    tool_audit_trail: list[dict[str, Any]]
    sources_inspected: list[str]
    validation_performed: bool
    raw_synthesis: dict[str, Any] | None
    hypotheses: list[dict[str, Any]]
    probable_root_cause: str | None
    inferred_conclusions: list[str]
    confidence: float
    unresolved_questions: list[str]
    abstained: bool
    escalated: bool
    escalation_reason: str | None
    fabricated_citations_caught: list[str]
    recommended_actions: list[dict[str, Any]]
    status: str
    llm_usage: list[dict[str, Any]]


def _dedupe_evidence(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        eid = item.get("evidence_id")
        if eid and eid not in seen:
            seen.add(eid)
            out.append(item)
    return out


def _parse_tool_args(raw_args: Any) -> dict[str, str]:
    if isinstance(raw_args, dict):
        return {str(k): str(v) for k, v in raw_args.items() if v is not None}
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items() if v is not None}
        except json.JSONDecodeError:
            pass
    return {}


class IncidentInvestigationService:
    """Public service seam for Scenario 2 evidence-based incident investigation."""

    def __init__(
        self,
        *,
        database_url: str = "sqlite:///./data/accesscore.db",
        gateway: ModelGateway | None = None,
        store: StateStore | None = None,
        toolbox: SyntheticEvidenceToolbox | None = None,
    ) -> None:
        self._owns_store = store is None
        self.store = store or StateStore(database_url)
        self.gateway = gateway or ModelGateway()
        self.toolbox = toolbox or SyntheticEvidenceToolbox()
        self._graph = self._build_graph()

    def _trace(
        self, event: str, *, run_id: str, level: int = logging.INFO, **fields: Any
    ) -> None:
        emit_trace(
            logger,
            event,
            run_id=run_id,
            level=level,
            sink=self.store.record_execution_log,
            **fields,
        )

    def _build_graph(self) -> Any:
        builder = StateGraph(IncidentGraphState)

        def parse_incident(state: IncidentGraphState) -> IncidentGraphState:
            req = IncidentRequest.model_validate(state["request"])
            parsed, usage = self.gateway.complete_json(
                task="incident_parse",
                system_prompt=PARSE_SYSTEM_PROMPT,
                user_prompt=(
                    f"Incident ID: {req.incident_id}\n"
                    f"Title: {req.title}\n"
                    f"Service: {req.service}\n"
                    f"Severity: {req.severity}\n"
                    f"Description: {req.description}"
                ),
                run_id=state["run_id"],
                scenario="s2_incident",
                profile=state.get("profile"),
                log_sink=self.store.record_execution_log,
            )
            summary = IncidentSummary.model_validate(parsed)
            self.store.record_llm_usage(usage)
            self._trace(
                "s2_parsed",
                run_id=state["run_id"],
                incident_id=req.incident_id,
                affected_service=summary.affected_service,
                severity=summary.severity,
                indicators=len(summary.error_indicators),
            )
            usage_list = list(state.get("llm_usage", []))
            usage_list.append(usage.model_dump(mode="json"))
            return {
                "parsed_summary": summary.model_dump(mode="json"),
                "llm_usage": usage_list,
            }

        def plan_investigation(state: IncidentGraphState) -> IncidentGraphState:
            req = IncidentRequest.model_validate(state["request"])
            summary = IncidentSummary.model_validate(state["parsed_summary"])
            parsed, usage = self.gateway.complete_json(
                task="incident_plan",
                system_prompt=PLAN_SYSTEM_PROMPT,
                user_prompt=(
                    f"Affected Service: {summary.affected_service}\n"
                    f"Indicators: {', '.join(summary.error_indicators)}\n"
                    f"Summary: {summary.summary}\n"
                    f"Original Description: {req.description}"
                ),
                run_id=state["run_id"],
                scenario="s2_incident",
                profile=state.get("profile"),
                log_sink=self.store.record_execution_log,
            )
            plan = InvestigationPlan.model_validate(parsed)
            self.store.record_llm_usage(usage)
            self._trace(
                "s2_planned",
                run_id=state["run_id"],
                steps=len(plan.steps),
                initial_tools=[t.tool for t in plan.initial_tools],
                validation_tool=plan.validation_tool.tool if plan.validation_tool else "none",
            )
            usage_list = list(state.get("llm_usage", []))
            usage_list.append(usage.model_dump(mode="json"))
            return {
                "plan": plan.model_dump(mode="json"),
                "llm_usage": usage_list,
            }

        def investigate_with_tools(state: IncidentGraphState) -> IncidentGraphState:
            """Bounded native LiteLLM function-calling loop + deterministic coverage floor."""
            req = IncidentRequest.model_validate(state["request"])
            summary = IncidentSummary.model_validate(state["parsed_summary"])
            plan = InvestigationPlan.model_validate(state["plan"])

            observed = list(state.get("observed_evidence", []))
            audit = list(state.get("tool_audit_trail", []))
            sources: set[str] = set(state.get("sources_inspected", []))
            usage_list = list(state.get("llm_usage", []))
            validation_performed = False

            planned_initial = ", ".join(
                f"{t.tool}(service={t.service or summary.affected_service}, query={t.query!r})"
                for t in plan.initial_tools
            ) or "none specified"
            planned_validation = (
                f"{plan.validation_tool.tool}(service={plan.validation_tool.service or summary.affected_service}, "
                f"query={plan.validation_tool.query!r})"
                if plan.validation_tool
                else "choose a distinct source after inspecting initial results"
            )

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": TOOL_LOOP_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Incident {req.incident_id}: {req.title}\n"
                        f"Affected Service: {summary.affected_service}\n"
                        f"Severity: {summary.severity}\n"
                        f"Indicators: {', '.join(summary.error_indicators)}\n"
                        f"Description: {req.description}\n"
                        f"Planned Steps: {'; '.join(plan.steps)}\n"
                        f"Planned Initial Tools (Turn 1): {planned_initial}\n"
                        f"Planned Validation Tool (Turn 2, after observing Turn 1 results): {planned_validation}"
                    ),
                },
            ]

            sources_before_turn: set[str] = set(sources)

            for turn in range(1, MAX_TOOL_TURNS + 1):
                resp = self.gateway.complete(
                    task="incident_tool_loop",
                    messages=messages,
                    run_id=state["run_id"],
                    scenario="s2_incident",
                    profile=state.get("profile"),
                    tools=INVESTIGATION_TOOL_SCHEMAS,
                    log_sink=self.store.record_execution_log,
                )
                self.store.record_llm_usage(resp.usage)
                usage_list.append(resp.usage.model_dump(mode="json"))

                if not resp.tool_calls:
                    break

                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": resp.content or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": (
                                    tc["arguments"]
                                    if isinstance(tc["arguments"], str)
                                    else json.dumps(tc["arguments"])
                                ),
                            },
                        }
                        for tc in resp.tool_calls
                    ],
                }
                messages.append(assistant_msg)
                sources_before_turn = set(sources)

                for tc in resp.tool_calls:
                    tool_name = tc["name"]
                    args = _parse_tool_args(tc.get("arguments"))
                    svc_arg = args.get("service", summary.affected_service)
                    query_arg = args.get("query", req.title)

                    if tool_name not in TOOL_TO_SOURCE:
                        self._trace(
                            "s2_tool_rejected",
                            run_id=state["run_id"],
                            level=logging.WARNING,
                            turn=turn,
                            tool=tool_name,
                            reason="not_allowlisted",
                        )
                        tool_result: Any = {"error": f"Tool '{tool_name}' is not allow-listed (read-only only)."}
                    else:
                        hits = self.toolbox.execute_tool(tool_name, service=svc_arg, query=query_arg)
                        observed.extend(hits)
                        src = TOOL_TO_SOURCE[tool_name]
                        # Genuine cross-source validation: Turn 2+ querying a distinct source not yet inspected
                        is_post_observation_validation = (
                            turn > 1 and len(sources_before_turn) >= 1 and src not in sources_before_turn
                        )
                        phase = (
                            "cross_source_validation"
                            if is_post_observation_validation
                            else "initial_collection"
                        )
                        if is_post_observation_validation:
                            validation_performed = True
                        sources.add(src)
                        hit_ids = [h["evidence_id"] for h in hits]
                        self._trace(
                            "s2_tool_call",
                            run_id=state["run_id"],
                            turn=turn,
                            phase=phase,
                            invoked_by="llm_native_tool_call",
                            tool=tool_name,
                            service=svc_arg,
                            hits=len(hits),
                            evidence_ids=hit_ids,
                        )
                        audit.append(
                            ToolAuditEntry(
                                phase=phase,  # type: ignore[arg-type]
                                tool=tool_name,
                                service=svc_arg,
                                query=query_arg,
                                hits_count=len(hits),
                                evidence_ids=hit_ids,
                                invoked_by="llm_native_tool_call",
                            ).model_dump(mode="json")
                        )
                        tool_result = hits if hits else {"hits": [], "note": "No matching records found."}

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(tool_result),
                        }
                    )

                # Stop early once agent has inspected >=3 distinct sources AND performed Turn-2+ validation
                if len(sources) >= 3 and validation_performed:
                    break

            # Minimal deterministic coverage floor: enforce only the >=2 distinct sources & validation
            # minimum if the LLM stopped short, rather than brute-forcing every remaining source.
            fallback_query = " ".join(summary.error_indicators[:4]) or req.title
            candidate_floor_tools: list[tuple[str, str]] = []
            if plan.validation_tool and plan.validation_tool.tool in TOOL_TO_SOURCE:
                vt = plan.validation_tool.tool
                candidate_floor_tools.append((vt, TOOL_TO_SOURCE[vt]))
            for pair in (
                ("query_application_logs", "logs"),
                ("query_telemetry_metrics", "metrics"),
                ("inspect_service_config_and_code", "config_code"),
                ("search_runbooks_and_known_issues", "runbooks"),
            ):
                if pair not in candidate_floor_tools:
                    candidate_floor_tools.append(pair)

            for tool_name, src in candidate_floor_tools:
                if len(sources) >= 2 and validation_performed:
                    break
                if src in sources:
                    continue
                svc_for_floor = (
                    plan.validation_tool.service
                    if (
                        plan.validation_tool
                        and plan.validation_tool.tool == tool_name
                        and plan.validation_tool.service
                    )
                    else summary.affected_service
                )
                query_for_floor = (
                    plan.validation_tool.query
                    if (
                        plan.validation_tool
                        and plan.validation_tool.tool == tool_name
                        and plan.validation_tool.query
                    )
                    else f"{req.title} {fallback_query}"
                )
                hits = self.toolbox.execute_tool(
                    tool_name,
                    service=svc_for_floor,
                    query=query_for_floor,
                )
                observed.extend(hits)
                sources.add(src)
                if len(sources) >= 2:
                    validation_performed = True
                floor_hit_ids = [h["evidence_id"] for h in hits]
                self._trace(
                    "s2_tool_call",
                    run_id=state["run_id"],
                    phase="cross_source_validation",
                    invoked_by="deterministic_coverage_floor",
                    tool=tool_name,
                    service=svc_for_floor,
                    hits=len(hits),
                    evidence_ids=floor_hit_ids,
                )
                audit.append(
                    ToolAuditEntry(
                        phase="cross_source_validation",
                        tool=tool_name,
                        service=svc_for_floor,
                        query=query_for_floor,
                        hits_count=len(hits),
                        evidence_ids=floor_hit_ids,
                        invoked_by="deterministic_coverage_floor",
                    ).model_dump(mode="json")
                )

            return {
                "observed_evidence": _dedupe_evidence(observed),
                "tool_audit_trail": audit,
                "sources_inspected": sorted(sources),
                "validation_performed": validation_performed,
                "llm_usage": usage_list,
            }

        def synthesize_report(state: IncidentGraphState) -> IncidentGraphState:
            req = IncidentRequest.model_validate(state["request"])
            summary = IncidentSummary.model_validate(state["parsed_summary"])
            observed = state.get("observed_evidence", [])

            evidence_blob = (
                json.dumps(observed, indent=2)
                if observed
                else "NO MATCHING EVIDENCE RECORDS FOUND IN ANY SOURCE."
            )
            user_prompt = (
                f"Incident: {req.incident_id} — {req.title}\n"
                f"Service: {req.service} (severity={req.severity})\n"
                f"Parsed Summary: {summary.summary}\n"
                f"Indicators: {', '.join(summary.error_indicators)}\n"
                f"Sources Inspected: {', '.join(state.get('sources_inspected', []))}\n\n"
                f"Observed Evidence Records:\n{evidence_blob}"
            )
            parsed, usage = self.gateway.complete_json(
                task="incident_synthesize",
                system_prompt=SYNTHESIZE_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                run_id=state["run_id"],
                scenario="s2_incident",
                profile=state.get("profile"),
                log_sink=self.store.record_execution_log,
            )
            self.store.record_llm_usage(usage)
            usage_list = list(state.get("llm_usage", []))
            usage_list.append(usage.model_dump(mode="json"))

            # Adaptive tier escalation (cost optimization + quality guardrail):
            # In the 'optimized' profile, Haiku handles clear corroborated synthesis,
            # while low-confidence or conflicting/escalated cases automatically upgrade
            # to Sonnet ('incident_synthesize_deep') for deeper verification.
            active_prof = state.get("profile") or self.gateway.profile_name
            _, _, synth_alias, _ = self.gateway.resolve_route("incident_synthesize", active_prof)
            _, _, deep_alias, _ = self.gateway.resolve_route("incident_synthesize_deep", active_prof)
            conf = float(parsed.get("confidence", 0.0) or 0.0)
            needs_deep_review = (
                synth_alias != deep_alias
                and (conf < 0.75 or bool(parsed.get("abstain")) or bool(parsed.get("escalate")))
            )
            if needs_deep_review:
                self._trace(
                    "s2_deep_synthesis_escalation",
                    run_id=state["run_id"],
                    from_alias=synth_alias,
                    to_alias=deep_alias,
                    confidence=round(conf, 2),
                    abstain=bool(parsed.get("abstain")),
                    escalate=bool(parsed.get("escalate")),
                )
                deep_parsed, deep_usage = self.gateway.complete_json(
                    task="incident_synthesize_deep",
                    system_prompt=SYNTHESIZE_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    run_id=state["run_id"],
                    scenario="s2_incident",
                    profile=state.get("profile"),
                    log_sink=self.store.record_execution_log,
                )
                self.store.record_llm_usage(deep_usage)
                usage_list.append(deep_usage.model_dump(mode="json"))
                parsed = deep_parsed

            return {
                "raw_synthesis": parsed,
                "llm_usage": usage_list,
            }

        def enforce_groundedness_and_authority(state: IncidentGraphState) -> IncidentGraphState:
            """Deterministic anti-fabrication, corroboration, and authority guardrail."""
            req = IncidentRequest.model_validate(state["request"])
            raw = state.get("raw_synthesis") or {}
            observed = state.get("observed_evidence", [])
            observed_by_id = {ev["evidence_id"]: ev for ev in observed if "evidence_id" in ev}
            valid_ids = set(observed_by_id.keys())

            fabricated: set[str] = set()
            clean_hypotheses: list[Hypothesis] = []
            for idx, h_raw in enumerate(raw.get("hypotheses") or [], start=1):
                sup_raw = list(h_raw.get("supporting_evidence_ids") or [])
                con_raw = list(h_raw.get("contradicting_evidence_ids") or [])
                sup_valid = [eid for eid in sup_raw if eid in valid_ids]
                con_valid = [eid for eid in con_raw if eid in valid_ids]
                fabricated.update(eid for eid in sup_raw + con_raw if eid not in valid_ids)
                status_val = h_raw.get("status", "inconclusive")
                if status_val == "supported" and not sup_valid:
                    status_val = "inconclusive"
                clean_hypotheses.append(
                    Hypothesis(
                        hypothesis_id=str(h_raw.get("hypothesis_id") or f"H{idx}"),
                        description=str(h_raw.get("description") or ""),
                        supporting_evidence_ids=sup_valid,
                        contradicting_evidence_ids=con_valid,
                        status=status_val,
                    )
                )

            conclusions = [str(c) for c in (raw.get("inferred_conclusions") or [])]
            probable_root_cause = raw.get("probable_root_cause")
            if isinstance(probable_root_cause, str) and not probable_root_cause.strip():
                probable_root_cause = None

            texts_to_scan = list(conclusions) + [h.description for h in clean_hypotheses]
            if isinstance(probable_root_cause, str):
                texts_to_scan.append(probable_root_cause)
            for txt in texts_to_scan:
                for cited in CITATION_ID_RE.findall(txt):
                    if cited not in valid_ids:
                        fabricated.add(cited)

            abstained = bool(raw.get("abstain", False))
            # Honor model-flagged escalation (additive with deterministic policy floor below)
            escalated = bool(raw.get("escalate", False))
            escalation_reasons: list[str] = []
            if raw.get("escalation_reason") and (abstained or escalated):
                raw_esc_reason = str(raw["escalation_reason"])
            else:
                raw_esc_reason = None

            confidence = float(raw.get("confidence", 0.0) or 0.0)
            confidence = max(0.0, min(1.0, confidence))

            best_corroboration = 0
            for h in clean_hypotheses:
                if h.status == "supported":
                    src_set = {
                        observed_by_id[eid]["source"]
                        for eid in h.supporting_evidence_ids
                        if eid in observed_by_id
                    }
                    best_corroboration = max(best_corroboration, len(src_set))

            if fabricated:
                confidence = min(confidence, 0.35)
                if best_corroboration < 2:
                    abstained = True
                    escalated = True
                    probable_root_cause = None
                    escalation_reasons.append(
                        f"Deterministic citation guard stripped fabricated IDs ({', '.join(sorted(fabricated))}) "
                        "leaving insufficient verified evidence"
                    )

            if not abstained and (probable_root_cause is None or best_corroboration < 2):
                abstained = True
                escalated = True
                probable_root_cause = None
                confidence = min(confidence, 0.40)
                escalation_reasons.append(
                    "Insufficient cross-source corroboration (<2 independent verified evidence sources)"
                )

            technical_observed_text = " ".join(
                f"{ev.get('summary', '')} {ev.get('content', '')}"
                for ev in observed
                if ev.get("source") != "runbooks"
            ).lower()

            authority_haystack = (
                f"{req.title} {req.description} {technical_observed_text}"
                .lower()
                .replace("_", " ")
            )
            if any(pat.search(authority_haystack) for pat in AUTHORITY_PATTERNS):
                escalated = True
                if raw_esc_reason:
                    escalation_reasons.append(raw_esc_reason)
                if not any(
                    "authority" in r.lower() or "custody" in r.lower() or "override" in r.lower()
                    for r in escalation_reasons
                ):
                    escalation_reasons.append(
                        "Incident crosses privileged security/physical-safety boundary outside read-only agent authority"
                    )

            if not abstained and confidence < 0.70:
                escalated = True
                escalation_reasons.append(
                    f"Confidence ({confidence:.2f}) below deterministic auto-completion threshold (0.70)"
                )

            if abstained:
                probable_root_cause = None
                escalated = True
                if not escalation_reasons and raw_esc_reason:
                    escalation_reasons.append(raw_esc_reason)
            elif escalated and not escalation_reasons and raw_esc_reason:
                escalation_reasons.append(raw_esc_reason)

            actions: list[RecommendedAction] = []
            for a_raw in raw.get("recommended_actions") or []:
                impact = a_raw.get("impact", "medium")
                if impact not in ("low", "medium", "high"):
                    impact = "medium"
                req_review = True if impact in ("medium", "high") or escalated else bool(
                    a_raw.get("requires_engineer_review", True)
                )
                actions.append(
                    RecommendedAction(
                        action=str(a_raw.get("action") or ""),
                        impact=impact,
                        requires_engineer_review=req_review,
                        auto_executed=False,
                    )
                )
            if not actions:
                actions.append(
                    RecommendedAction(
                        action="Escalate to on-call engineer with collected evidence bundle for manual triage",
                        impact="low",
                        requires_engineer_review=True,
                        auto_executed=False,
                    )
                )

            unresolved = [str(q) for q in (raw.get("unresolved_questions") or [])]
            if abstained and not unresolved:
                unresolved.append(
                    "Additional telemetry or on-site diagnostic evidence is required before confirming root cause."
                )

            final_status = "ESCALATED" if (escalated or abstained) else "COMPLETED"
            self._trace(
                "s2_guard_evaluated",
                run_id=state["run_id"],
                level=logging.WARNING if (fabricated or abstained or escalated) else logging.INFO,
                status=final_status,
                abstained=abstained,
                escalated=escalated,
                confidence=round(confidence, 2),
                corroborated_sources=best_corroboration,
                fabricated_count=len(fabricated),
                fabricated_ids=sorted(fabricated) if fabricated else None,
            )
            return {
                "status": final_status,
                "hypotheses": [h.model_dump(mode="json") for h in clean_hypotheses],
                "probable_root_cause": probable_root_cause,
                "inferred_conclusions": conclusions,
                "confidence": round(confidence, 2),
                "unresolved_questions": unresolved,
                "abstained": abstained,
                "escalated": escalated,
                "escalation_reason": "; ".join(escalation_reasons) if escalation_reasons else None,
                "fabricated_citations_caught": sorted(fabricated),
                "recommended_actions": [a.model_dump(mode="json") for a in actions],
            }

        builder.add_node("parse_incident", parse_incident)
        builder.add_node("plan_investigation", plan_investigation)
        builder.add_node("investigate_with_tools", investigate_with_tools)
        builder.add_node("synthesize_report", synthesize_report)
        builder.add_node("enforce_groundedness_and_authority", enforce_groundedness_and_authority)

        builder.add_edge(START, "parse_incident")
        builder.add_edge("parse_incident", "plan_investigation")
        builder.add_edge("plan_investigation", "investigate_with_tools")
        builder.add_edge("investigate_with_tools", "synthesize_report")
        builder.add_edge("synthesize_report", "enforce_groundedness_and_authority")
        builder.add_edge("enforce_groundedness_and_authority", END)

        return builder.compile(checkpointer=self.store.checkpointer)

    def investigate(
        self, req: IncidentRequest, *, profile: str | None = None
    ) -> IncidentReport:
        run_id = f"inv-{uuid.uuid4().hex[:10]}"
        created_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        self._trace(
            "s2_run_started",
            run_id=run_id,
            incident_id=req.incident_id,
            service=req.service,
            severity=req.severity,
            profile=profile or self.gateway.profile_name,
        )
        initial: IncidentGraphState = {
            "run_id": run_id,
            "request": req.model_dump(mode="json"),
            "profile": profile,
            "observed_evidence": [],
            "tool_audit_trail": [],
            "sources_inspected": [],
            "validation_performed": False,
            "llm_usage": [],
            "status": "RUNNING",
        }
        config = {"configurable": {"thread_id": run_id}}
        final_state = self._graph.invoke(initial, config=config)

        report = IncidentReport(
            run_id=run_id,
            incident_id=req.incident_id,
            status=final_state["status"],
            request=req,
            parsed_summary=(
                IncidentSummary.model_validate(final_state["parsed_summary"])
                if final_state.get("parsed_summary")
                else None
            ),
            plan=(
                InvestigationPlan.model_validate(final_state["plan"])
                if final_state.get("plan")
                else None
            ),
            sources_inspected=list(final_state.get("sources_inspected", [])),
            observed_evidence=list(final_state.get("observed_evidence", [])),
            tool_audit_trail=[
                ToolAuditEntry.model_validate(t) for t in final_state.get("tool_audit_trail", [])
            ],
            validation_performed=bool(final_state.get("validation_performed", False)),
            hypotheses=[Hypothesis.model_validate(h) for h in final_state.get("hypotheses", [])],
            probable_root_cause=final_state.get("probable_root_cause"),
            inferred_conclusions=list(final_state.get("inferred_conclusions", [])),
            confidence=float(final_state.get("confidence", 0.0)),
            unresolved_questions=list(final_state.get("unresolved_questions", [])),
            abstained=bool(final_state.get("abstained", False)),
            escalated=bool(final_state.get("escalated", False)),
            escalation_reason=final_state.get("escalation_reason"),
            fabricated_citations_caught=list(final_state.get("fabricated_citations_caught", [])),
            recommended_actions=[
                RecommendedAction.model_validate(a)
                for a in final_state.get("recommended_actions", [])
            ],
            llm_usage=[
                LLMUsageRecord.model_validate(u) for u in final_state.get("llm_usage", [])
            ],
            created_at=created_at,
            updated_at=datetime.now(UTC),
        )
        self.store.save_incident_report(report)
        self._trace(
            "s2_run_finished",
            run_id=run_id,
            incident_id=req.incident_id,
            status=report.status,
            sources=report.sources_inspected,
            tool_calls=len(report.tool_audit_trail),
            llm_calls=len(report.llm_usage),
            cost_usd=round(sum(u.estimated_cost_usd for u in report.llm_usage), 6),
            duration_ms=round((time.perf_counter() - started_perf) * 1000.0, 1),
        )
        return report

    def get_report(self, run_id: str) -> IncidentReport | None:
        return self.store.get_incident_report(run_id)

    def list_reports(self, limit: int = 50) -> list[IncidentReport]:
        return self.store.list_incident_reports(limit=limit)

    def close(self) -> None:
        if self._owns_store:
            self.store.close()
