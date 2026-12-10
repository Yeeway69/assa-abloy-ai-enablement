"""Unit tests for centralized LiteLLM ModelGateway cost controls & restart hydration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from accesscore.api import create_app
from accesscore.gateway import ModelGateway, SpendCapExceededError
from accesscore.persistence import StateStore
from accesscore.schemas import LLMUsageRecord


class RecordingTransport:
    """Minimal deterministic LiteLLM transport fake recording every outbound call."""

    def __init__(self, content: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.content = content or json.dumps({"ok": True})

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "id": f"rec-{len(self.calls)}",
            "model": kwargs["model"],
            "choices": [{"message": {"role": "assistant", "content": self.content}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 80},
        }


def test_optimized_profile_caches_identical_prompts_while_baseline_does_not() -> None:
    transport = RecordingTransport()
    gw = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile="optimized",
        spend_cap_usd=15.0,
        completion_fn=transport,
    )

    r1 = gw.complete(
        task="change_classify",
        messages=[
            {"role": "system", "content": "Return JSON."},
            {"role": "user", "content": "Same prompt body"},
        ],
    )
    r2 = gw.complete(
        task="change_classify",
        messages=[
            {"role": "system", "content": "Return JSON."},
            {"role": "user", "content": "Same prompt body"},
        ],
    )

    assert len(transport.calls) == 1
    assert r1.usage.cache_hit is False
    assert r2.usage.cache_hit is True
    assert r2.usage.estimated_cost_usd == 0.0
    assert r2.content == r1.content

    # Baseline disables caching -> dispatches both identical calls
    gw.complete(
        task="change_classify",
        profile="baseline",
        messages=[
            {"role": "system", "content": "Return JSON."},
            {"role": "user", "content": "Same prompt body"},
        ],
    )
    gw.complete(
        task="change_classify",
        profile="baseline",
        messages=[
            {"role": "system", "content": "Return JSON."},
            {"role": "user", "content": "Same prompt body"},
        ],
    )
    assert len(transport.calls) == 3


def test_optimized_profile_trims_oversized_messages_to_context_budget() -> None:
    transport = RecordingTransport()
    gw = ModelGateway(
        config_path=Path("config/models.yaml"),
        profile="optimized",
        spend_cap_usd=15.0,
        completion_fn=transport,
    )

    huge_prompt = "x" * 12_000
    gw.complete(
        task="change_classify",
        messages=[{"role": "user", "content": huge_prompt}],
    )
    sent_opt = transport.calls[0]["messages"][0]["content"]
    assert "[trimmed by profile context budget]" in sent_opt
    assert len(sent_opt) < 6200

    gw.complete(
        task="change_classify",
        profile="baseline",
        messages=[{"role": "user", "content": huge_prompt}],
    )
    sent_base = transport.calls[1]["messages"][0]["content"]
    assert sent_base == huge_prompt


def test_app_startup_hydrates_cumulative_spend_cap_from_database(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'spend_hydration.db'}"
    store = StateStore(db_url)
    store.record_llm_usage(
        LLMUsageRecord(
            call_id="llm-prior-1",
            run_id="chg-prior",
            scenario="s1_workflow",
            task="change_classify",
            profile="baseline",
            model_alias="sonnet",
            litellm_model="anthropic/claude-sonnet-5-5",
            input_tokens=5000,
            output_tokens=2000,
            latency_ms=1200.0,
            retries=0,
            cache_hit=False,
            estimated_cost_usd=14.99,
        )
    )
    store.close()

    # Cold-start a brand-new app against the same DB with a $15.00 cap
    app = create_app(database_url=db_url, model_profile="baseline", spend_cap_usd=15.0)
    gw: ModelGateway = app.state.gateway
    assert gw.total_spend_usd == pytest.approx(14.99, abs=1e-6)

    # Next call would exceed $15.00 cap -> fail closed before reaching provider
    with pytest.raises(SpendCapExceededError):
        gw.complete(
            task="change_classify",
            messages=[{"role": "user", "content": "Triggers spend guard"}],
        )
    app.state.store.close()


def test_postgres_state_store_uses_separate_keepalive_connection_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_pools: list[dict[str, Any]] = []
    executed_sql: list[str] = []

    class FakeCursor:
        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def execute(self, sql: str, _params: Any = None) -> None:
            executed_sql.append(sql)

        def fetchone(self) -> None:
            return None

        def fetchall(self) -> list[Any]:
            return []

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    class FakeConnCtx:
        def __enter__(self) -> FakeConn:
            return FakeConn()

        def __exit__(self, *_args: Any) -> None:
            return None

    class FakePool:
        check_connection = object()

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.closed = False
            created_pools.append(kwargs)

        def connection(self) -> FakeConnCtx:
            return FakeConnCtx()

        def close(self) -> None:
            self.closed = True

    class FakePostgresSaver:
        def __init__(self, pool: Any) -> None:
            self.pool = pool
            self.setup_called = False

        def setup(self) -> None:
            self.setup_called = True

    import langgraph.checkpoint.postgres as pg_ckpt
    import psycopg_pool

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", FakePool)
    monkeypatch.setattr(pg_ckpt, "PostgresSaver", FakePostgresSaver)

    store = StateStore("postgresql://user:pass@localhost:5432/accesscore?sslmode=require")
    assert store.backend == "postgres"
    assert len(created_pools) == 2
    assert store._pool is not store._ckpt_pool
    assert store.checkpointer.pool is store._ckpt_pool
    assert store.checkpointer.setup_called is True
    for pool_cfg in created_pools:
        assert pool_cfg["check"] is FakePool.check_connection
        assert pool_cfg["kwargs"]["keepalives"] == 1
        assert pool_cfg["kwargs"]["keepalives_idle"] == 60
    assert any("CREATE TABLE IF NOT EXISTS execution_logs" in s for s in executed_sql)
    store.close()
    assert store._pool is None and store._ckpt_pool is None
