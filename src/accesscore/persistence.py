"""Durable persistence abstraction: SQLite locally, PostgreSQL on Azure.

Both LangGraph checkpoints and application audit/idempotency tables live in the
same database selected by DATABASE_URL, ensuring parity between local testing
and Azure Container Apps + Azure Database for PostgreSQL Flexible Server.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from accesscore.schemas import IncidentReport, LLMUsageRecord, WorkflowRun


class StateStore:
    """Dual-backend store (SQLite default, PostgreSQL when DATABASE_URL is postgres).

    Uses dedicated connections for application tables vs. LangGraph checkpoints
    (plus a thread lock on app-table access) so LangGraph's internal checkpointer
    transactions never race with node-side telemetry writes.
    """

    def __init__(self, database_url: str = "sqlite:///./data/accesscore.db") -> None:
        self.database_url = database_url
        self.backend = "postgres" if database_url.startswith(("postgres://", "postgresql://")) else "sqlite"
        self._lock = threading.RLock()
        self._conn: Any = None
        self._ckpt_conn: Any = None
        self.checkpointer: Any = None
        self._init_backend()
        self._ensure_tables()

    def _init_backend(self) -> None:
        if self.backend == "sqlite":
            raw_path = self.database_url.removeprefix("sqlite:///")
            if raw_path != ":memory:":
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(raw_path, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._conn = conn
            if raw_path == ":memory:":
                self._ckpt_conn = conn
            else:
                ckpt_conn = sqlite3.connect(raw_path, timeout=30.0, check_same_thread=False)
                ckpt_conn.execute("PRAGMA journal_mode=WAL;")
                ckpt_conn.execute("PRAGMA busy_timeout=5000;")
                self._ckpt_conn = ckpt_conn
            self.checkpointer = SqliteSaver(self._ckpt_conn)
            self.checkpointer.setup()
        else:
            import psycopg
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg.rows import dict_row

            self._conn = psycopg.connect(self.database_url, autocommit=True, row_factory=dict_row)
            self._ckpt_conn = psycopg.connect(
                self.database_url, autocommit=True, row_factory=dict_row
            )
            self.checkpointer = PostgresSaver(self._ckpt_conn)
            self.checkpointer.setup()

    def _ph(self) -> str:
        return "%s" if self.backend == "postgres" else "?"

    def _ensure_tables(self) -> None:
        ddl_workflow = """
        CREATE TABLE IF NOT EXISTS workflow_runs (
            run_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
        ddl_usage = """
        CREATE TABLE IF NOT EXISTS llm_usage (
            call_id TEXT PRIMARY KEY,
            run_id TEXT,
            scenario TEXT NOT NULL,
            task TEXT NOT NULL,
            profile TEXT NOT NULL,
            model_alias TEXT NOT NULL,
            litellm_model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            latency_ms REAL NOT NULL,
            retries INTEGER NOT NULL,
            cache_hit INTEGER NOT NULL,
            estimated_cost_usd REAL NOT NULL,
            timestamp TEXT NOT NULL
        );
        """
        ddl_incidents = """
        CREATE TABLE IF NOT EXISTS incident_runs (
            run_id TEXT PRIMARY KEY,
            incident_id TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
        cur = self._conn.cursor()
        cur.execute(ddl_workflow)
        cur.execute(ddl_usage)
        cur.execute(ddl_incidents)
        if self.backend == "sqlite":
            self._conn.commit()
        cur.close()

    def save_workflow_run(self, run: WorkflowRun) -> None:
        p = self._ph()
        sql = f"""
        INSERT INTO workflow_runs (run_id, idempotency_key, status, payload_json, created_at, updated_at)
        VALUES ({p}, {p}, {p}, {p}, {p}, {p})
        ON CONFLICT(run_id) DO UPDATE SET
            status = excluded.status,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    run.run_id,
                    run.idempotency_key,
                    run.status,
                    run.model_dump_json(),
                    run.created_at.isoformat(),
                    run.updated_at.isoformat(),
                ),
            )
            if self.backend == "sqlite":
                self._conn.commit()
            cur.close()

    def get_workflow_run(self, run_id: str) -> WorkflowRun | None:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(f"SELECT payload_json FROM workflow_runs WHERE run_id = {p}", (run_id,))
            row = cur.fetchone()
            cur.close()
        if not row:
            return None
        return WorkflowRun.model_validate_json(row["payload_json"])

    def get_workflow_by_idempotency_key(self, idempotency_key: str) -> WorkflowRun | None:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT payload_json FROM workflow_runs WHERE idempotency_key = {p}",
                (idempotency_key,),
            )
            row = cur.fetchone()
            cur.close()
        if not row:
            return None
        return WorkflowRun.model_validate_json(row["payload_json"])

    def list_workflow_runs(self, limit: int = 50) -> list[WorkflowRun]:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT payload_json FROM workflow_runs ORDER BY created_at DESC LIMIT {p}",
                (limit,),
            )
            rows = cur.fetchall()
            cur.close()
        return [WorkflowRun.model_validate_json(r["payload_json"]) for r in rows]

    def save_incident_report(self, report: IncidentReport) -> None:
        p = self._ph()
        sql = f"""
        INSERT INTO incident_runs (run_id, incident_id, status, payload_json, created_at, updated_at)
        VALUES ({p}, {p}, {p}, {p}, {p}, {p})
        ON CONFLICT(run_id) DO UPDATE SET
            status = excluded.status,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    report.run_id,
                    report.incident_id,
                    report.status,
                    report.model_dump_json(),
                    report.created_at.isoformat(),
                    report.updated_at.isoformat(),
                ),
            )
            if self.backend == "sqlite":
                self._conn.commit()
            cur.close()

    def get_incident_report(self, run_id: str) -> IncidentReport | None:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(f"SELECT payload_json FROM incident_runs WHERE run_id = {p}", (run_id,))
            row = cur.fetchone()
            cur.close()
        if not row:
            return None
        return IncidentReport.model_validate_json(row["payload_json"])

    def list_incident_reports(self, limit: int = 50) -> list[IncidentReport]:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT payload_json FROM incident_runs ORDER BY created_at DESC LIMIT {p}",
                (limit,),
            )
            rows = cur.fetchall()
            cur.close()
        return [IncidentReport.model_validate_json(r["payload_json"]) for r in rows]

    def record_llm_usage(self, usage: LLMUsageRecord) -> None:
        p = self._ph()
        sql = f"""
        INSERT INTO llm_usage (
            call_id, run_id, scenario, task, profile, model_alias, litellm_model,
            input_tokens, output_tokens, latency_ms, retries, cache_hit,
            estimated_cost_usd, timestamp
        ) VALUES ({', '.join([p] * 14)})
        ON CONFLICT(call_id) DO NOTHING
        """
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    usage.call_id,
                    usage.run_id,
                    usage.scenario,
                    usage.task,
                    usage.profile,
                    usage.model_alias,
                    usage.litellm_model,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.latency_ms,
                    usage.retries,
                    1 if usage.cache_hit else 0,
                    usage.estimated_cost_usd,
                    usage.timestamp.isoformat(),
                ),
            )
            if self.backend == "sqlite":
                self._conn.commit()
            cur.close()

    def list_llm_usage(self, limit: int = 200) -> list[LLMUsageRecord]:
        p = self._ph()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT * FROM llm_usage ORDER BY timestamp DESC LIMIT {p}",
                (limit,),
            )
            rows = cur.fetchall()
            cur.close()
        return [
            LLMUsageRecord(
                call_id=r["call_id"],
                run_id=r["run_id"],
                scenario=r["scenario"],
                task=r["task"],
                profile=r["profile"],
                model_alias=r["model_alias"],
                litellm_model=r["litellm_model"],
                input_tokens=int(r["input_tokens"]),
                output_tokens=int(r["output_tokens"]),
                latency_ms=float(r["latency_ms"]),
                retries=int(r["retries"]),
                cache_hit=bool(r["cache_hit"]),
                estimated_cost_usd=float(r["estimated_cost_usd"]),
                timestamp=r["timestamp"],
            )
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            if self._ckpt_conn is not None and self._ckpt_conn is not self._conn:
                self._ckpt_conn.close()
            self._ckpt_conn = None
            if self._conn is not None:
                self._conn.close()
                self._conn = None
