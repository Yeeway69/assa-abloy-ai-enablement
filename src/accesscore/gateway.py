"""Centralized LiteLLM model gateway — the single permitted model call site.

Architectural guard (./check Gate 2) enforces that no other module imports
`litellm` or direct provider SDKs. All routing profiles, model aliases,
pricing fallbacks, context caps, and response caching live in config/models.yaml.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Prevent slow remote GitHub cost-map fetches on cold start or offline tests.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm  # noqa: E402
import yaml  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from accesscore.observability import LogSink, emit_trace  # noqa: E402
from accesscore.schemas import LLMUsageRecord  # noqa: E402

logger = logging.getLogger("accesscore.gateway")

# Keep LiteLLM console output structured through our application logger, and drop
# model-unsupported params (e.g. temperature=0 on Claude 5.5 thinking models).
litellm.suppress_debug_info = True
litellm.drop_params = True


class SpendCapExceededError(RuntimeError):
    """Raised before dispatching a call when projected spend exceeds SPEND_CAP_USD."""


class ModelGatewayError(RuntimeError):
    """Raised when LiteLLM fails after retries and fallback."""


class ModelSpec(BaseModel):
    litellm_model: str
    fallback_model: str | None = None
    input_cost_per_mtok: float = Field(ge=0.0)
    output_cost_per_mtok: float = Field(ge=0.0)
    max_tokens: int = Field(default=1024, ge=64)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    notes: str = ""


class ProfileSpec(BaseModel):
    description: str = ""
    context_max_chars: int = Field(default=12000, ge=500)
    enable_cache: bool = False
    task_routes: dict[str, str]


class GatewayConfig(BaseModel):
    version: int = 1
    default_profile: str = "optimized"
    models: dict[str, ModelSpec]
    profiles: dict[str, ProfileSpec]


@dataclass
class GatewayResponse:
    content: str
    usage: LLMUsageRecord
    tool_calls: list[dict[str, Any]]
    raw_message: dict[str, Any]


def _extract_json_block(text: str) -> dict[str, Any]:
    """Parse JSON from a raw model response, tolerating markdown code fences."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    elif not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Model JSON response must be a JSON object")
    return parsed


def _response_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


class ModelGateway:
    """Single LiteLLM entrypoint with routing, telemetry, caching, and spend cap."""

    def __init__(
        self,
        *,
        config_path: Path | str = Path("config/models.yaml"),
        profile: str | None = None,
        spend_cap_usd: float = 15.0,
        completion_fn: Callable[..., Any] | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        log_sink: LogSink | None = None,
    ) -> None:
        raw_cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
        self.config = GatewayConfig.model_validate(raw_cfg)
        self.profile_name = profile or self.config.default_profile
        if self.profile_name not in self.config.profiles:
            raise ValueError(f"Unknown model profile '{self.profile_name}'")
        self.spend_cap_usd = float(spend_cap_usd)
        self._completion_fn = completion_fn or litellm.completion
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.log_sink = log_sink
        self.total_spend_usd: float = 0.0
        self.usage_log: list[LLMUsageRecord] = []
        self._cache: dict[str, tuple[str, list[dict[str, Any]], dict[str, Any], int, int]] = {}

    @property
    def active_profile(self) -> ProfileSpec:
        return self.config.profiles[self.profile_name]

    def resolve_route(self, task: str, profile: str | None = None) -> tuple[str, ProfileSpec, str, ModelSpec]:
        pname = profile or self.profile_name
        prof = self.config.profiles[pname]
        if task not in prof.task_routes:
            raise ValueError(f"Task '{task}' has no route in profile '{pname}'")
        alias = prof.task_routes[task]
        return pname, prof, alias, self.config.models[alias]

    def _estimate_worst_case_cost(self, prompt_chars: int, spec: ModelSpec) -> float:
        est_input_tokens = max(1, prompt_chars // 3)
        return (est_input_tokens / 1_000_000.0) * spec.input_cost_per_mtok + (
            spec.max_tokens / 1_000_000.0
        ) * spec.output_cost_per_mtok

    def _compute_cost(
        self, litellm_model: str, spec: ModelSpec, input_tokens: int, output_tokens: int
    ) -> float:
        try:
            cost = litellm.completion_cost(
                model=litellm_model,
                prompt_tokens=input_tokens,
                completion_tokens=output_tokens,
            )
            if isinstance(cost, (int, float)) and cost > 0:
                return round(float(cost), 8)
        except Exception:
            pass
        fallback = (input_tokens / 1_000_000.0) * spec.input_cost_per_mtok + (
            output_tokens / 1_000_000.0
        ) * spec.output_cost_per_mtok
        return round(fallback, 8)

    def _trim_messages(self, messages: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
        trimmed: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str) and len(content) > max_chars:
                msg = {
                    **msg,
                    "content": content[:max_chars] + "\n...[trimmed by profile context budget]",
                }
            trimmed.append(msg)
        return trimmed

    def complete(
        self,
        *,
        task: str,
        messages: list[dict[str, Any]],
        run_id: str | None = None,
        scenario: str = "s1_workflow",
        profile: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        log_sink: LogSink | None = None,
    ) -> GatewayResponse:
        sink = log_sink or self.log_sink
        pname, prof, alias, spec = self.resolve_route(task, profile)
        trimmed_messages = self._trim_messages(messages, prof.context_max_chars)
        prompt_chars = sum(len(str(m.get("content", ""))) for m in trimmed_messages)

        cache_key = hashlib.sha256(
            json.dumps(
                {
                    "model": spec.litellm_model,
                    "messages": trimmed_messages,
                    "tools": tools or [],
                    "temperature": spec.temperature,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        if prof.enable_cache and cache_key in self._cache:
            content, tool_calls, raw_msg, _in_tok, _out_tok = self._cache[cache_key]
            usage = LLMUsageRecord(
                call_id=f"llm-{uuid.uuid4().hex[:10]}",
                run_id=run_id,
                scenario=scenario,
                task=task,
                profile=pname,
                model_alias=alias,
                litellm_model=spec.litellm_model,
                input_tokens=0,
                output_tokens=0,
                latency_ms=0.2,
                retries=0,
                cache_hit=True,
                estimated_cost_usd=0.0,
            )
            self.usage_log.append(usage)
            emit_trace(
                logger,
                "litellm_cache_hit",
                run_id=run_id,
                sink=sink,
                scenario=scenario,
                task=task,
                profile=pname,
                model=spec.litellm_model,
                cost_usd=0.0,
            )
            return GatewayResponse(
                content=content,
                usage=usage,
                tool_calls=tool_calls,
                raw_message=raw_msg,
            )

        projected = self.total_spend_usd + self._estimate_worst_case_cost(prompt_chars, spec)
        if projected > self.spend_cap_usd:
            emit_trace(
                logger,
                "litellm_spend_cap_blocked",
                run_id=run_id,
                level=logging.WARNING,
                sink=sink,
                scenario=scenario,
                task=task,
                projected_usd=round(projected, 6),
                spend_cap_usd=self.spend_cap_usd,
            )
            raise SpendCapExceededError(
                f"Projected spend ${projected:.4f} exceeds hard cap ${self.spend_cap_usd:.4f}"
            )

        candidate_models = [spec.litellm_model]
        if spec.fallback_model and spec.fallback_model != spec.litellm_model:
            candidate_models.append(spec.fallback_model)

        last_exc: Exception | None = None
        retries_used = 0
        start_time = time.perf_counter()

        for model_idx, model_name in enumerate(candidate_models):
            attempts_for_model = self.max_retries + 1 if model_idx == 0 else 1
            for attempt in range(attempts_for_model):
                call_kwargs: dict[str, Any] = {
                    "model": model_name,
                    "messages": trimmed_messages,
                    "max_tokens": spec.max_tokens,
                    "timeout": 60,
                }
                if spec.temperature is not None:
                    call_kwargs["temperature"] = spec.temperature
                if tools:
                    call_kwargs["tools"] = tools
                    if tool_choice:
                        call_kwargs["tool_choice"] = tool_choice
                try:
                    raw = self._completion_fn(**call_kwargs)
                    latency_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                    choices = _response_field(raw, "choices", [])
                    first_choice = choices[0]
                    raw_message_obj = _response_field(first_choice, "message", {})
                    content = _response_field(raw_message_obj, "content", "") or ""
                    raw_tool_calls = _response_field(raw_message_obj, "tool_calls", None) or []
                    tool_calls: list[dict[str, Any]] = []
                    for tc in raw_tool_calls:
                        fn = _response_field(tc, "function", {})
                        tool_calls.append(
                            {
                                "id": _response_field(tc, "id", f"tc-{uuid.uuid4().hex[:8]}"),
                                "name": _response_field(fn, "name", ""),
                                "arguments": _response_field(fn, "arguments", "{}"),
                            }
                        )
                    raw_msg_dict = {
                        "role": _response_field(raw_message_obj, "role", "assistant"),
                        "content": content,
                        "tool_calls": tool_calls,
                    }
                    usage_obj = _response_field(raw, "usage", {}) or {}
                    in_tokens = int(_response_field(usage_obj, "prompt_tokens", 0) or 0)
                    out_tokens = int(_response_field(usage_obj, "completion_tokens", 0) or 0)
                    cost_usd = self._compute_cost(model_name, spec, in_tokens, out_tokens)
                    self.total_spend_usd = round(self.total_spend_usd + cost_usd, 8)

                    usage_rec = LLMUsageRecord(
                        call_id=f"llm-{uuid.uuid4().hex[:10]}",
                        run_id=run_id,
                        scenario=scenario,
                        task=task,
                        profile=pname,
                        model_alias=alias,
                        litellm_model=model_name,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        latency_ms=latency_ms,
                        retries=retries_used,
                        cache_hit=False,
                        estimated_cost_usd=cost_usd,
                    )
                    self.usage_log.append(usage_rec)
                    if prof.enable_cache:
                        self._cache[cache_key] = (
                            content,
                            tool_calls,
                            raw_msg_dict,
                            in_tokens,
                            out_tokens,
                        )
                    emit_trace(
                        logger,
                        "litellm_call",
                        run_id=run_id,
                        sink=sink,
                        scenario=scenario,
                        task=task,
                        profile=pname,
                        model=model_name,
                        in_tok=in_tokens,
                        out_tok=out_tokens,
                        latency_ms=round(latency_ms, 1),
                        retries=retries_used,
                        tool_calls=len(tool_calls),
                        cost_usd=cost_usd,
                    )
                    return GatewayResponse(
                        content=content,
                        usage=usage_rec,
                        tool_calls=tool_calls,
                        raw_message=raw_msg_dict,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    retries_used += 1
                    emit_trace(
                        logger,
                        "litellm_retry",
                        run_id=run_id,
                        level=logging.WARNING,
                        sink=sink,
                        task=task,
                        model=model_name,
                        attempt=attempt + 1,
                        err=type(exc).__name__,
                    )
                    if attempt + 1 < attempts_for_model and self.retry_backoff_seconds > 0:
                        time.sleep(self.retry_backoff_seconds * (2**attempt))

        raise ModelGatewayError(f"LiteLLM call failed for task '{task}': {last_exc}") from last_exc

    def complete_json(
        self,
        *,
        task: str,
        system_prompt: str,
        user_prompt: str,
        run_id: str | None = None,
        scenario: str = "s1_workflow",
        profile: str | None = None,
        log_sink: LogSink | None = None,
    ) -> tuple[dict[str, Any], LLMUsageRecord]:
        sink = log_sink or self.log_sink
        resp = self.complete(
            task=task,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            run_id=run_id,
            scenario=scenario,
            profile=profile,
            log_sink=sink,
        )
        try:
            return _extract_json_block(resp.content), resp.usage
        except (json.JSONDecodeError, ValueError) as exc:
            emit_trace(
                logger,
                "litellm_json_parse_retry",
                run_id=run_id,
                level=logging.WARNING,
                sink=sink,
                task=task,
                err=type(exc).__name__,
            )
            repair_resp = self.complete(
                task=task,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                    {
                        "role": "user",
                        "content": (
                            "Your previous reply was truncated or invalid JSON. "
                            "Return ONLY a single compact, strictly valid JSON object "
                            "matching the schema, keeping every string short (<= 140 chars)."
                        ),
                    },
                ],
                run_id=run_id,
                scenario=scenario,
                profile=profile,
                log_sink=sink,
            )
            return _extract_json_block(repair_resp.content), repair_resp.usage
