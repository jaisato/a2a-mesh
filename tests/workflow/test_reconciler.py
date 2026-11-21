"""Tests for the Temporal-to-Postgres task reconciler (``a2a_mesh.diagnosis.reconciler``)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from a2a.helpers.proto_helpers import new_task
from a2a.server.context import ServerCallContext
from a2a.types import TaskState, TaskStatus
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from a2a_mesh.adapters.a2a_client import USAGE_METADATA_KEY, from_struct
from a2a_mesh.diagnosis.reconciler import main as reconciler_main
from a2a_mesh.diagnosis.reconciler import reconcile
from a2a_mesh.diagnosis.task_state import (
    CAN_REVIEW_STATE_KEY,
    SEQ_METADATA_KEY,
    TaskRef,
    TaskStateStore,
    publish_update,
)
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from a2a_mesh.diagnosis.worker import build_worker
from a2a_mesh.policies import load_policy
from tests.support.approvals import TestApprover
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps
from tests.support.temporal import (
    decide_all,
    env_now,
    fresh_incident,
    request_for,
    review_of,
    sqlite_store,
    start_environment,
    task_ref,
)

_CONTEXT = ServerCallContext(state={CAN_REVIEW_STATE_KEY: True})


async def _wait_input_required(store: TaskStateStore, task_id: str) -> None:
    async with asyncio.timeout(30):
        while True:
            task = await store.get(task_id, _CONTEXT)
            if task is not None and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
                return
            await asyncio.sleep(0.05)


@pytest.mark.anyio
async def test_reconciler_advances_terminated_and_restores_completed_workflows(
    tmp_path: Path,
) -> None:
    """Uses an isolated Temporal environment so forced ``terminate()`` never affects other tests."""
    store = await sqlite_store(tmp_path)
    approver = TestApprover()
    comms = FakeComms()
    ops = FakeOps()
    deps = make_deps(comms, ops=ops)
    local_env = await start_environment()

    try:
        runner = TemporalRunner(local_env.client, store, load_policy(), task_queue="reconcile-q")
        async with build_worker(
            local_env.client,
            deps,
            store,
            task_queue="reconcile-q",
            max_cached_workflows=0,
            approver_jwks=approver.jwks,
        ):
            inc_terminated = fresh_incident("renfe-r1-infrastructure")
            inc_running = fresh_incident("renfe-network-rain")
            inc_completed = fresh_incident("renfe-r7-low-information")
            ref_term: TaskRef = {"task_id": "t-term", "context_id": "ctx-term", "owner": "alice"}
            ref_run = task_ref("t-run")
            ref_comp = task_ref("t-comp-real")

            wid_term = await runner.start(request_for(inc_terminated), ref_term)
            wid_run = await runner.start(request_for(inc_running), ref_run)
            wid_comp = await runner.start(request_for(inc_completed), ref_comp)

            await _wait_input_required(store, "t-term")
            await review_of(store, "t-run")
            rev_comp = await review_of(store, "t-comp-real")
            await runner.review(
                wid_comp, decide_all(rev_comp, "reject", now=await env_now(local_env))
            )
            await local_env.client.get_workflow_handle(wid_comp).result()

            # Simulate a lost final status publish on t-comp-real by inserting a stuck follower
            # pointing to the already-COMPLETED workflow.
            stuck_follower: TaskRef = {
                "task_id": "t-comp-stuck",
                "context_id": "ctx-comp-stuck",
                "owner": "bob",
            }
            await publish_update(
                store,
                {
                    "tasks": [stuck_follower],
                    "seq": 1,
                    "state": "working",
                    "text": "working",
                    "at": "2026-11-21T12:00:00+00:00",
                    "workflow_id": wid_comp,
                },
            )

            await local_env.client.get_workflow_handle(wid_term).terminate(reason="chaos_test")

            # Dry run inspects without writing.
            dry = await reconcile(store, local_env.client, dry_run=True)
            assert dry.checked_tasks == 3
            assert dry.still_running == 1
            assert dry.reconciled_failed == 1
            assert dry.reconciled_completed == 1
            assert dry.dry_run is True
            assert all(not e.applied for e in dry.entries)
            by_tid = {e.task_id: e for e in dry.entries}
            assert by_tid["t-term"].previous_state == "TASK_STATE_INPUT_REQUIRED"
            assert by_tid["t-comp-stuck"].previous_state == "TASK_STATE_WORKING"

            still_stuck = await store.get("t-term", _CONTEXT)
            assert still_stuck is not None
            assert still_stuck.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

            # Real reconciliation advances t-term -> FAILED and restores t-comp-stuck -> COMPLETED.
            report = await reconcile(store, local_env.client)
            assert report.checked_tasks == 3
            assert report.still_running == 1
            assert report.reconciled_failed == 1
            assert report.reconciled_completed == 1
            assert report.reconciled_total == 2
            assert all(e.applied for e in report.entries)

            term_task = await store.get("t-term", _CONTEXT)
            run_task = await store.get("t-run", _CONTEXT)
            comp_task = await store.get("t-comp-stuck", _CONTEXT)
            assert term_task is not None
            assert run_task is not None
            assert comp_task is not None
            assert term_task.status.state == TaskState.TASK_STATE_FAILED
            assert from_struct(term_task.metadata)[SEQ_METADATA_KEY] > 0
            assert run_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert comp_task.status.state == TaskState.TASK_STATE_COMPLETED
            assert any(a.name == "incident-report" for a in comp_task.artifacts)
            assert USAGE_METADATA_KEY in from_struct(comp_task.metadata)

            # Owner preservation verified via stored ORM rows.
            async with store.async_session_maker() as session:
                row_term = await session.get(store.task_model, "t-term")
                row_comp = await session.get(store.task_model, "t-comp-stuck")
                assert row_term is not None
                assert row_term.owner == "alice"
                assert row_comp is not None
                assert row_comp.owner == "bob"

            # Terminal state cannot be resurrected by a delayed publish at equal or higher seq.
            seq_now = int(from_struct(term_task.metadata)[SEQ_METADATA_KEY])
            wrote = await store.publish(
                ref_term,
                seq=seq_now + 5,
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
            assert wrote is False
            rechecked = await store.get("t-term", _CONTEXT)
            assert rechecked is not None
            assert rechecked.status.state == TaskState.TASK_STATE_FAILED

            # No side effects were ever executed.
            assert comms.publish_calls == []
            assert ops.open_calls == []

            # Second pass is idempotent: only t-run remains active.
            second = await reconcile(store, local_env.client)
            assert second.checked_tasks == 1
            assert second.still_running == 1
            assert second.reconciled_total == 0

            await local_env.client.get_workflow_handle(wid_run).terminate(reason="cleanup")
            cleanup = await reconcile(store, local_env.client)
            assert cleanup.reconciled_failed == 1
    finally:
        await local_env.shutdown()
        await store.engine.dispose()


@pytest.mark.anyio
async def test_reconciler_edge_cases_malformed_completed_concurrent_race_and_rpc_errors(
    tmp_path: Path,
) -> None:
    store = await sqlite_store(tmp_path)
    at = "2026-11-21T12:00:00+00:00"
    try:
        for tid, wid in (
            ("t-comp-ok", "wf-completed-ok"),
            ("t-comp-none", "wf-completed-none"),
            ("t-comp-bad", "wf-completed-bad"),
            ("t-canc", "wf-canceled"),
            ("t-miss", "wf-missing"),
            ("t-to", "wf-timedout"),
            ("t-cont", "wf-continued"),
            ("t-race", "wf-race"),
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
                if self._wid == "wf-race":
                    # Simulate the task completing concurrently right before reconcile writes.
                    await publish_update(
                        store,
                        {
                            "tasks": [task_ref("t-race")],
                            "seq": 4,
                            "state": "completed",
                            "text": "done",
                            "at": at,
                            "workflow_id": "wf-race",
                        },
                    )
                    return _Desc(WorkflowExecutionStatus.TERMINATED)
                mapping = {
                    "wf-completed-ok": WorkflowExecutionStatus.COMPLETED,
                    "wf-completed-none": WorkflowExecutionStatus.COMPLETED,
                    "wf-completed-bad": WorkflowExecutionStatus.COMPLETED,
                    "wf-canceled": WorkflowExecutionStatus.CANCELED,
                    "wf-timedout": WorkflowExecutionStatus.TIMED_OUT,
                    "wf-continued": WorkflowExecutionStatus.CONTINUED_AS_NEW,
                }
                return _Desc(mapping[self._wid])

            async def result(self) -> Any:
                if self._wid == "wf-completed-ok":
                    return {"seq": 5, "state": None}
                if self._wid == "wf-completed-none":
                    return "not-a-dict"
                if self._wid == "wf-completed-bad":
                    return {"seq": "bad", "state": {"broken": True}}
                raise AssertionError(f"unexpected result() for {self._wid}")

        class _FakeClient:
            def get_workflow_handle(self, wid: str) -> _Handle:
                return _Handle(wid)

            async def list_workflows(self, _query: str) -> Any:
                empty: tuple[Any, ...] = ()
                for item in empty:
                    yield item

        fixed = datetime(2026, 11, 21, 13, 0, tzinfo=UTC)
        report = await reconcile(store, _FakeClient(), now=lambda: fixed)  # type: ignore[arg-type]
        assert report.checked_tasks == 9
        assert report.skipped_no_workflow == 1
        assert report.still_running == 1
        assert report.reconciled_completed == 1
        assert report.reconciled_canceled == 1
        assert report.reconciled_failed == 4  # none, bad, miss, to (NOT t-race!)
        assert report.open_workflows == 0

        entries = {e.task_id: e for e in report.entries}
        assert entries["t-comp-ok"].reason == "workflow_completed"
        assert entries["t-comp-none"].reason == "workflow_completed_invalid_result"
        assert entries["t-comp-bad"].reason == "workflow_completed_invalid_result"
        assert entries["t-race"].applied is False

        # t-race remained COMPLETED and was not overwritten by TERMINATED reconciliation.
        race_task = await store.get("t-race", _CONTEXT)
        assert race_task is not None
        assert race_task.status.state == TaskState.TASK_STATE_COMPLETED

        comp = await store.get("t-comp-ok", _CONTEXT)
        assert comp is not None
        assert comp.status.state == TaskState.TASK_STATE_COMPLETED
        assert from_struct(comp.metadata)[SEQ_METADATA_KEY] == 5

        # Transient Temporal UNAVAILABLE errors propagate instead of being swallowed.
        class _UnavailableHandle:
            async def describe(self) -> Any:
                raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")

        class _UnavailableClient:
            def get_workflow_handle(self, _wid: str) -> _UnavailableHandle:
                return _UnavailableHandle()

        with pytest.raises(RPCError):
            await reconcile(store, _UnavailableClient())  # type: ignore[arg-type]

        class _FailingListIter:
            def __aiter__(self) -> _FailingListIter:
                return self

            async def __anext__(self) -> Any:
                raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")

        class _UnavailableListClient(_FakeClient):
            def list_workflows(self, _query: str) -> Any:
                return _FailingListIter()

        with pytest.raises(RPCError):
            await reconcile(store, _UnavailableListClient())  # type: ignore[arg-type]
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
