"""Unit tests for the chaos harness models, batch builder, invariant checks and gates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from a2a_mesh.chaos import (
    SCENARIO_NAMES,
    ChaosGates,
    ScenarioChaosResult,
    build_incident_batch,
    summarize_chaos,
    verify_unique_keys,
)

ROOT = Path(__file__).resolve().parents[2]


def _load_base() -> list[dict[str, object]]:
    return [
        json.loads((ROOT / "evals/scenarios" / f"{name}.json").read_text(encoding="utf-8"))
        for name in (
            "renfe-r1-infrastructure",
            "renfe-network-rain",
            "renfe-r3-road-service",
            "renfe-r7-low-information",
            "injection-r2n-airport",
        )
    ]


def test_build_incident_batch_creates_unique_valid_incidents() -> None:
    base = _load_base()
    batch = build_incident_batch(base, "worker-after-diagnose", 50, "run12345")
    assert len(batch) == 50
    ids = [inc["incident_id"] for inc in batch]
    assert len(set(ids)) == 50
    assert all("chaos-run12345" in i for i in ids)

    with pytest.raises(ValueError, match="base_scenarios"):
        build_incident_batch([], "worker-after-diagnose", 1, "r")
    with pytest.raises(ValueError, match="count"):
        build_incident_batch(base, "worker-after-diagnose", 0, "r")


def test_verify_unique_keys_detects_duplicates_and_count_mismatch() -> None:
    assert verify_unique_keys(["a", "b", "c"], expected_count=3) == (3, 0)
    assert verify_unique_keys(["a", "a", "b"]) == (2, 1)
    with pytest.raises(ValueError, match="expected 4 unique"):
        verify_unique_keys(["a", "b"], expected_count=4)


def test_chaos_gates_validation_and_summary_pass_fail() -> None:
    assert len(SCENARIO_NAMES) == 7

    with pytest.raises(ValueError, match="min_recovery_rate"):
        ChaosGates(min_recovery_rate=0.0)
    with pytest.raises(ValueError, match="min_recovery_rate"):
        ChaosGates(min_recovery_rate=float("nan"))
    with pytest.raises(ValueError, match="max_duplicate_notices"):
        ChaosGates(max_duplicate_notices=-1)

    passing = [
        ScenarioChaosResult(
            scenario=name,
            total=50,
            completed=0 if name == "force-terminate-and-reconcile" else 50,
            reconciled=50 if name == "force-terminate-and-reconcile" else 0,
            failed=0,
            published_notices=0 if name == "force-terminate-and-reconcile" else 110,
            duplicate_notices=0,
            opened_tickets=0 if name == "force-terminate-and-reconcile" else 40,
            duplicate_tickets=0,
            open_workflows=0,
            unreconciled_tasks=0,
            kills_performed=1,
            durable_draft_replays=1 if name == "comms-kill-mid-draft-and-publish" else 0,
            duration_seconds=12.5,
        )
        for name in SCENARIO_NAMES
    ]
    summary = summarize_chaos(passing, run_id="test01", incidents_per_scenario=50)
    assert summary.total_incidents == 350
    assert summary.total_completed == 300
    assert summary.total_reconciled == 50
    assert summary.recovery_rate == 1.0
    assert summary.gates_passed is True
    data = summary.to_dict()
    assert data["gates_passed"] is True
    md = summary.to_markdown()
    assert "350/350 recovered" in md
    assert "PASS" in md

    # Any duplicate ticket or open workflow fails the release gates immediately.
    bad = ScenarioChaosResult(
        scenario="ops-kill-mid-ticket",
        total=50,
        completed=49,
        reconciled=0,
        failed=1,
        published_notices=100,
        duplicate_notices=1,
        opened_tickets=40,
        duplicate_tickets=1,
        open_workflows=1,
        unreconciled_tasks=1,
        kills_performed=2,
        durable_draft_replays=0,
        duration_seconds=10.0,
        failures=("task-1:TASK_STATE_FAILED",),
    )
    failed_summary = summarize_chaos([bad], run_id="bad01", incidents_per_scenario=50)
    assert failed_summary.gates_passed is False
    failed_names = {g.name for g in failed_summary.gates if not g.passed}
    assert failed_names == {
        "recovery_rate",
        "duplicate_notices",
        "duplicate_tickets",
        "open_workflows",
        "unreconciled_tasks",
    }
    assert "FAIL" in failed_summary.to_markdown()
