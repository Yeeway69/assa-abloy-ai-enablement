"""Offline tests verifying evaluation dataset structure and deterministic grading."""

from __future__ import annotations

import json
from pathlib import Path

from evals.run_evals import run_benchmark


def test_eval_datasets_meet_minimum_qualification_gate() -> None:
    s1 = json.loads(Path("evals/datasets/s1_workflow.json").read_text(encoding="utf-8"))
    s2 = json.loads(Path("evals/datasets/s2_incident.json").read_text(encoding="utf-8"))
    assert len(s1) >= 10
    assert len(s2) >= 10
    assert any(c["category"] in {"failure", "failure_recovery"} for c in s1)
    assert any(c["expected"]["expect_abstain"] for c in s2)
    assert any(c["expected"]["expect_escalate"] for c in s2)


def test_offline_benchmark_proves_cost_savings_and_quality_guardrail() -> None:
    summary = run_benchmark(mode="offline", profiles=["baseline", "optimized"], save_results=False)
    comp = summary["comparison"]
    assert comp["quality_guardrail_passed"] is True
    assert comp["cost_reduction_pct"] > 50.0
    assert comp["s1_optimized_pass_rate"] >= 0.9
    assert comp["s2_optimized_pass_rate"] >= 0.9
