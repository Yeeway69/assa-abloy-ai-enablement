"""FastAPI REST API & single-URL Web Control Plane for AccessCore."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from accesscore import __version__
from accesscore.agents.incident_investigator import IncidentInvestigationService
from accesscore.gateway import ModelGateway, ModelGatewayError, SpendCapExceededError
from accesscore.observability import emit_trace
from accesscore.persistence import StateStore
from accesscore.provenance import compute_code_digest, resolve_build_commit, resolve_code_commit
from accesscore.schemas import ChangeRequest, HumanDecision, IncidentRequest, utc_now
from accesscore.tools.evidence_sources import SAMPLE_INCIDENTS
from accesscore.workflows.change_intake import (
    ChangeWorkflowService,
    SelfApprovalForbiddenError,
)

load_dotenv()

_log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
logging.getLogger("accesscore").setLevel(_log_level)
logger = logging.getLogger("accesscore.api")

STATIC_DIR = Path(__file__).parent / "static"
EVAL_SUMMARY_PATH = Path("evals/results/summary.json")


def create_app(
    *,
    database_url: str | None = None,
    model_profile: str | None = None,
    spend_cap_usd: float | None = None,
    gateway: ModelGateway | None = None,
    store: StateStore | None = None,
    eval_summary_path: Path = EVAL_SUMMARY_PATH,
    instance_name: str | None = None,
) -> FastAPI:
    db_url = database_url or os.getenv("DATABASE_URL", "sqlite:///./data/accesscore.db")
    profile = model_profile or os.getenv("MODEL_PROFILE", "optimized")
    cap = spend_cap_usd if spend_cap_usd is not None else float(os.getenv("SPEND_CAP_USD", "15.0"))
    cfg_path = Path(os.getenv("MODEL_CONFIG_PATH", "config/models.yaml"))

    shared_store = store or StateStore(db_url)
    shared_gateway = gateway or ModelGateway(
        config_path=cfg_path,
        profile=profile,
        spend_cap_usd=cap,
        log_sink=shared_store.record_execution_log,
    )
    if shared_gateway.log_sink is None:
        shared_gateway.log_sink = shared_store.record_execution_log
    # Hydrate cumulative spend from durable DB so the hard spend cap survives
    # Azure Container Apps scale-to-zero restarts.
    persisted_spend = sum(
        u.estimated_cost_usd for u in shared_store.list_llm_usage(limit=5000)
    )
    shared_gateway.total_spend_usd = round(
        max(shared_gateway.total_spend_usd, persisted_spend), 8
    )
    s1_service = ChangeWorkflowService(
        store=shared_store, gateway=shared_gateway, instance_name=instance_name
    )
    s2_service = IncidentInvestigationService(store=shared_store, gateway=shared_gateway)
    started_at = utc_now().isoformat()
    build_commit = resolve_build_commit()
    code_commit = resolve_code_commit()
    code_digest = compute_code_digest()

    emit_trace(
        logger,
        "api_startup",
        instance=s1_service.instance_name,
        db_backend=shared_store.backend,
        model_profile=shared_gateway.profile_name,
        persisted_spend_usd=round(shared_gateway.total_spend_usd, 6),
        spend_cap_usd=shared_gateway.spend_cap_usd,
        git_commit=build_commit,
        code_digest=code_digest,
    )

    app = FastAPI(
        title="AccessCore AI Enablement Platform",
        description=(
            "ASSA ABLOY AI Enablement Engineer Technical Assessment — "
            "S1 Durable AI Workflow Orchestration (Primary) & "
            "S2 Evidence-Based AI Incident Investigation Agent (Secondary). "
            "100% synthetic non-confidential data."
        ),
        version=__version__,
    )

    app.state.store = shared_store
    app.state.gateway = shared_gateway
    app.state.s1 = s1_service
    app.state.s2 = s2_service

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def control_plane_ui() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        if not html_path.exists():
            return HTMLResponse("<h1>AccessCore API Ready</h1>")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "database_backend": shared_store.backend,
            "model_profile": shared_gateway.profile_name,
            "total_spend_usd": round(shared_gateway.total_spend_usd, 6),
            "spend_cap_usd": shared_gateway.spend_cap_usd,
            "instance": s1_service.instance_name,
            "started_at": started_at,
            "git_commit": build_commit,
            "code_commit": code_commit,
            "code_digest": code_digest,
        }

    # --- Scenario 1 (Primary): Durable Engineering Change Workflow ---
    @app.post("/api/v1/workflows/changes")
    def submit_change(
        req: ChangeRequest,
        background_tasks: BackgroundTasks,
        profile_override: str | None = Query(default=None, alias="profile"),
        async_mode: bool = Query(default=False),
    ) -> Any:
        try:
            if async_mode:
                pending, is_duplicate = s1_service.enqueue_change(req)
                if is_duplicate:
                    return JSONResponse(status_code=200, content=pending.model_dump(mode="json"))
                background_tasks.add_task(
                    s1_service.execute_enqueued,
                    pending.run_id,
                    profile=profile_override,
                    retry_delay_override=0.45,
                )
                return JSONResponse(status_code=202, content=pending.model_dump(mode="json"))
            run = s1_service.submit_change(req, profile=profile_override)
            return run.model_dump(mode="json")
        except SpendCapExceededError as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except (ValueError, ModelGatewayError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/workflows/changes")
    def list_changes(limit: int = Query(default=25, ge=1, le=100)) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in s1_service.list_runs(limit=limit)]

    @app.get("/api/v1/workflows/changes/{run_id}")
    def get_change(run_id: str) -> dict[str, Any]:
        run = s1_service.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Workflow run '{run_id}' not found")
        return run.model_dump(mode="json")

    @app.post("/api/v1/workflows/changes/{run_id}/decision")
    def submit_change_decision(run_id: str, decision: HumanDecision) -> dict[str, Any]:
        try:
            run = s1_service.submit_decision(run_id, decision)
            return run.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SelfApprovalForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # --- Scenario 2 (Secondary): Evidence-Based Incident Investigation ---
    @app.get("/api/v1/incidents/samples")
    def get_incident_samples() -> list[dict[str, Any]]:
        return SAMPLE_INCIDENTS

    @app.post("/api/v1/incidents/investigate")
    def investigate_incident(
        req: IncidentRequest,
        profile_override: str | None = Query(default=None, alias="profile"),
    ) -> dict[str, Any]:
        try:
            report = s2_service.investigate(req, profile=profile_override)
            return report.model_dump(mode="json")
        except SpendCapExceededError as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except (ValueError, ModelGatewayError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/incidents")
    def list_incidents(limit: int = Query(default=25, ge=1, le=100)) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in s2_service.list_reports(limit=limit)]

    @app.get("/api/v1/incidents/{run_id}")
    def get_incident(run_id: str) -> dict[str, Any]:
        report = s2_service.get_report(run_id)
        if report is None:
            raise HTTPException(status_code=404, detail=f"Incident run '{run_id}' not found")
        return report.model_dump(mode="json")

    # --- Shared LiteLLM Telemetry & Evaluation Summary ---
    @app.get("/api/v1/telemetry/summary")
    def telemetry_summary() -> dict[str, Any]:
        records = shared_store.list_llm_usage(limit=500)
        by_model: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "retries": 0,
                "cache_hits": 0,
                "total_latency_ms": 0.0,
                "estimated_cost_usd": 0.0,
            }
        )
        by_profile: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"calls": 0, "estimated_cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
        )
        total_cost = 0.0
        for rec in records:
            m = by_model[rec.litellm_model]
            m["calls"] += 1
            m["input_tokens"] += rec.input_tokens
            m["output_tokens"] += rec.output_tokens
            m["retries"] += rec.retries
            m["cache_hits"] += 1 if rec.cache_hit else 0
            m["total_latency_ms"] += rec.latency_ms
            m["estimated_cost_usd"] = round(m["estimated_cost_usd"] + rec.estimated_cost_usd, 6)

            p = by_profile[rec.profile]
            p["calls"] += 1
            p["input_tokens"] += rec.input_tokens
            p["output_tokens"] += rec.output_tokens
            p["estimated_cost_usd"] = round(p["estimated_cost_usd"] + rec.estimated_cost_usd, 6)
            total_cost += rec.estimated_cost_usd

        model_rows = []
        for model_name, stats in sorted(by_model.items()):
            avg_lat = round(stats["total_latency_ms"] / stats["calls"], 1) if stats["calls"] else 0.0
            model_rows.append(
                {
                    "model": model_name,
                    "calls": stats["calls"],
                    "input_tokens": stats["input_tokens"],
                    "output_tokens": stats["output_tokens"],
                    "avg_latency_ms": avg_lat,
                    "retries": stats["retries"],
                    "cache_hits": stats["cache_hits"],
                    "estimated_cost_usd": stats["estimated_cost_usd"],
                }
            )

        return {
            "active_profile": shared_gateway.profile_name,
            "spend_cap_usd": shared_gateway.spend_cap_usd,
            "persisted_total_cost_usd": round(total_cost, 6),
            "total_calls": len(records),
            "by_model": model_rows,
            "by_profile": dict(by_profile),
            "recent_calls": [r.model_dump(mode="json") for r in records[:15]],
        }

    @app.get("/api/v1/logs")
    def get_execution_logs(
        run_id: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        entries = shared_store.list_execution_logs(run_id=run_id, limit=limit)
        return {
            "run_id": run_id,
            "count": len(entries),
            "entries": entries,
        }

    @app.get("/api/v1/evals/latest")
    def latest_eval_summary() -> dict[str, Any]:
        if not eval_summary_path.exists():
            return {"available": False, "message": "No evaluation summary generated yet."}
        data = json.loads(eval_summary_path.read_text(encoding="utf-8"))
        eval_digest = data.get("code_digest")
        return {
            "available": True,
            "deployed_git_commit": build_commit,
            "deployed_code_commit": code_commit,
            "deployed_code_digest": code_digest,
            "matches_deployed_code": bool(eval_digest and eval_digest == code_digest),
            **data,
        }

    return app


app = create_app()
