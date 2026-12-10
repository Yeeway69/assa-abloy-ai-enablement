"""Structured execution trace logging (stdout logfmt + durable per-run capture).

Every lifecycle event emits a single unquoted logfmt line via standard Python
logging (clean in both `az containerapp logs show` and Azure Log Analytics) and
can also be persisted to `StateStore.execution_logs` via an explicit `sink`
callback so any run's complete start-to-finish trace is inspectable across
process restarts with zero global mutable state.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import Any

from accesscore.schemas import utc_now

LogSink = Callable[[dict[str, Any]], None]


def _fmt_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".") if abs(value) < 1 else f"{value:.2f}"
    if isinstance(value, (list, tuple, set)):
        items = [str(v) for v in value]
        raw = ",".join(items) if items else "none"
    else:
        raw = str(value)
    cleaned = " ".join(raw.split())
    if len(cleaned) > 160:
        cleaned = cleaned[:157] + "..."
    if not cleaned:
        return "-"
    if any(ch in cleaned for ch in (" ", "\t", '"')):
        return cleaned.replace('"', "'").replace(" ", "_")
    return cleaned


def format_trace_line(event: str, *, run_id: str | None = None, **fields: Any) -> str:
    """Render an unquoted, single-line logfmt trace message."""
    parts = [event]
    if run_id is not None:
        parts.append(f"run_id={_fmt_value(run_id)}")
    for key, val in fields.items():
        if val is None:
            continue
        parts.append(f"{key}={_fmt_value(val)}")
    return " ".join(parts)


def emit_trace(
    log: logging.Logger,
    event: str,
    *,
    run_id: str | None = None,
    level: int = logging.INFO,
    sink: LogSink | None = None,
    **fields: Any,
) -> str:
    """Emit a structured trace line to stdout logging and optionally persist by run_id."""
    message = format_trace_line(event, run_id=run_id, **fields)
    log.log(level, "%s", message)

    if run_id and sink is not None:
        record = {
            "timestamp": utc_now().isoformat(),
            "level": logging.getLevelName(level),
            "logger": log.name,
            "event": event,
            "run_id": run_id,
            "message": message,
        }
        with contextlib.suppress(Exception):
            sink(record)
    return message
