"""Tests for the Temporal-to-Postgres task reconciler (``a2a_mesh.diagnosis.reconciler``)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.diagnosis.reconciler import main as reconciler_main
from a2a_mesh.diagnosis.reconciler import reconcile
from a2a_mesh.diagnosis.task_state import SEQ_METADATA_KEY, publish_update
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from a2a_mesh.diagnosis.worker import build_worker
from a2a_mesh.policies import load_policy
from tests.support.approvals import TestApprover
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps
from tests.support.temporal import (
    fresh_incident,
    request_for,
    review_of,
    sqlite_store,
    task_ref,
)

_CONTEXT = ServerCallContext()


@pytest.mark.anyio
async def test_reconciler_advances_forcefully_terminated_workflows_and_leaves_running_alone(
    env: WorkflowEnvironment, tmp_path: Path
) -> None:
    store = await sqlite_store(tmp_path)
    approver = TestApprover()
    comms = FakeComms()
    ops = FakeOps()
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, load_policy(), task_queue="reconcile-q")

    try:
        async with build_worker(
            env.client,
            deps,
            store,
            task_queue="reconcile-q",
            max_cached_workflows=0,
            approver_jwks=approver.jwks,
        ):
            inc_terminated = fresh_incident("renfe-r1-infrastructure")
            inc_running = fresh_incident("renfe-network-rain")
            ref_term = task_ref("t-term")
            ref_run = task_ref("t-run")
            wid_term = await runner.start(request_for(inc_terminated), ref_term)
            wid_run = await runner.start(request_for(inc_running), ref_run)

            # Both reach HITL input-required before one is forcefully terminated.
            await review_of(store, "t-term")
            await review_of(store, "t-run")

            await env.client.get_workflow_handle(wid_term).terminate(reason="chaos_test")

            # Dry run inspects without writing.
            dry = await reconcile(store, env.client, dry_run=True)
            assert dry.checked_tasks == 2
            assert dry.still_running == 1
            assert dry.reconciled_failed == 1
            assert dry.dry_run is True
            still_stuck = await store.get("t-term", _CONTEXT)
            assert still_stuck is not None
            assert still_stuck.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

            # Real reconciliation advances t-term to FAILED monotonically and leaves t-run intact.
            report = await reconcile(store, env.client)
            assert report.checked_tasks == 2
            assert report.still_running == 1
            assert report.reconciled_failed == 1
            assert report.reconciled_total == 1
            assert report.to_dict()["reconciled_failed"] == 1

            term_task = await store.get("t-term", _CONTEXT)
            run_task = await store.get("t-run", _CONTEXT)
            assert term_task is not None
            assert run_task is not None
            assert term_task.status.state == TaskState.TASK_STATE_FAILED
            assert from_struct(term_task.metadata)[SEQ_METADATA_KEY] > 0
            assert run_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            # No side effects were ever executed for either workflow.
            assert comms.publish_calls == []
            assert ops.open_calls == []

            # Second pass is idempotent: t-term is no longer active.
            second = await reconcile(store, env.client)
            assert second.checked_tasks == 1
            assert second.still_running == 1
            assert second.reconciled_total == 0

            # Clean up the still-running workflow.
            await env.client.get_workflow_handle(wid_run).terminate(reason="cleanup")
            cleanup = await reconcile(store, env.client)
            assert cleanup.reconciled_failed == 1
    finally:
        await store.engine.dispose()


@pytest.mark.anyio
async def test_reconciler_handles_completed_canceled_missing_and_unlinked_tasks(
    tmp_path: Path,
) -> None:
    store = await sqlite_store(tmp_path)
    at = "2026-11-21T12:00:00+00:00"
    try:
        for tid, wid in (
            ("t-comp", "wf-completed"),
            ("t-canc", "wf-canceled"),
            ("t-miss", "wf-missing"),
            ("t-to", "wf-timedout"),
            ("t-cont", "wf-continued"),
        ):
            await publish_update(
                store,
                {
                    "tasks": [task_ref(tid)],
                    "seq": 1,
                    "state": "working",
                    "text": "working",
                    "at": at,
                    "workflow_id": wid,
                },
            )
        # Task without mesh.workflow_id metadata is skipped cleanly.
        from a2a.helpers.proto_helpers import new_task

        await store.save(new_task("t-nowf", "ctx-nowf", TaskState.TASK_STATE_WORKING), _CONTEXT)

        class _Desc:
            def __init__(self, status: WorkflowExecutionStatus) -> None:
                self.status = status

        class _Handle:
            def __init__(self, wid: str) -> None:
                self._wid = wid

            async def describe(self) -> _Desc:
                if self._wid == "wf-missing":
                    raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
                mapping = {
                    "wf-completed": WorkflowExecutionStatus.COMPLETED,
                    "wf-canceled": WorkflowExecutionStatus.CANCELED,
                    "wf-timedout": WorkflowExecutionStatus.TIMED_OUT,
                    "wf-continued": WorkflowExecutionStatus.CONTINUED_AS_NEW,
                }
                return _Desc(mapping[self._wid])

            async def result(self) -> dict[str, Any]:
                assert self._wid == "wf-completed"
                return {"seq": 5, "state": None}

        class _FakeClient:
            def get_workflow_handle(self, wid: str) -> _Handle:
                return _Handle(wid)

            async def list_workflows(self, _query: str) -> Any:
                empty: tuple[Any, ...] = ()
                for item in empty:
                    yield item

        fixed = datetime(2026, 11, 21, 13, 0, tzinfo=UTC)
        report = await reconcile(store, _FakeClient(), now=lambda: fixed)  # type: ignore[arg-type]
        assert report.checked_tasks == 6
        assert report.skipped_no_workflow == 1
        assert report.still_running == 1
        assert report.reconciled_completed == 1
        assert report.reconciled_canceled == 1
        assert report.reconciled_failed == 2
        assert report.open_workflows == 0

        comp = await store.get("t-comp", _CONTEXT)
        canc = await store.get("t-canc", _CONTEXT)
        miss = await store.get("t-miss", _CONTEXT)
        to_task = await store.get("t-to", _CONTEXT)
        assert comp is not None
        assert comp.status.state == TaskState.TASK_STATE_COMPLETED
        assert from_struct(comp.metadata)[SEQ_METADATA_KEY] == 5
        assert canc is not None
        assert canc.status.state == TaskState.TASK_STATE_CANCELED
        assert miss is not None
        assert miss.status.state == TaskState.TASK_STATE_FAILED
        assert to_task is not None
        assert to_task.status.state == TaskState.TASK_STATE_FAILED
    finally:
        await store.engine.dispose()


def test_reconciler_cli_outputs_json_and_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from a2a_mesh.diagnosis.reconciler import ReconciliationReport

    fake_report = ReconciliationReport(
        checked_tasks=3,
        still_running=1,
        reconciled_completed=0,
        reconciled_failed=2,
        reconciled_canceled=0,
        skipped_no_workflow=0,
        open_workflows=1,
        dry_run=True,
        entries=(),
    )

    async def fake_run_cli(dry_run: bool) -> ReconciliationReport:
        await asyncio.sleep(0)
        assert dry_run in (True, False)
        return fake_report

    monkeypatch.setattr("a2a_mesh.diagnosis.reconciler._run_cli", fake_run_cli)
    assert reconciler_main(["--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reconciled_failed"] == 2
    assert reconciler_main([]) == 0
    assert "reconciled=2" in capsys.readouterr().out
