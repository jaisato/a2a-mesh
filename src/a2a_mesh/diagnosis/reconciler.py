"""Temporal-to-Postgres task reconciler (``mesh-reconcile``).

Detects A2A tasks stuck in non-terminal states (``submitted``, ``working``, ``input-required``) in
``mesh_diagnosis`` whose underlying Temporal ``IncidentResponseWorkflow`` has already closed
(terminated, timed out, failed, canceled, completed without publishing its final state, or missing)
and advances them monotonically under row locks to their terminal A2A state without executing any
side effects.
"""

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, cast

from a2a.types import TaskState
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.service import RPCError, RPCStatusCode

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.diagnosis.graph import IncidentState
from a2a_mesh.diagnosis.runner import IncidentResult
from a2a_mesh.diagnosis.settings import Backends
from a2a_mesh.diagnosis.task_state import (
    SEQ_METADATA_KEY,
    WORKFLOW_METADATA_KEY,
    TaskRef,
    TaskStateStore,
    publish_reconciled,
)

__all__ = [
    "ReconciledTask",
    "ReconciliationReport",
    "main",
    "reconcile",
]

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReconciledTask:
    task_id: str
    workflow_id: str
    previous_state: str
    new_state: str
    reason: str
    applied: bool


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    checked_tasks: int
    still_running: int
    reconciled_completed: int
    reconciled_failed: int
    reconciled_canceled: int
    skipped_no_workflow: int
    open_workflows: int
    dry_run: bool
    entries: tuple[ReconciledTask, ...]

    @property
    def reconciled_total(self) -> int:
        return self.reconciled_completed + self.reconciled_failed + self.reconciled_canceled

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_tasks": self.checked_tasks,
            "still_running": self.still_running,
            "reconciled_total": self.reconciled_total,
            "reconciled_completed": self.reconciled_completed,
            "reconciled_failed": self.reconciled_failed,
            "reconciled_canceled": self.reconciled_canceled,
            "skipped_no_workflow": self.skipped_no_workflow,
            "open_workflows": self.open_workflows,
            "dry_run": self.dry_run,
            "entries": [asdict(entry) for entry in self.entries],
        }


async def _describe_workflow(
    client: Client, wid: str
) -> tuple[WorkflowExecutionStatus | None, Any]:
    """Return ``(status, completed_result)`` for ``wid``; ``(None, None)`` when NOT_FOUND."""
    handle = client.get_workflow_handle(wid)
    try:
        description = await handle.describe()
    except RPCError as error:
        if error.status == RPCStatusCode.NOT_FOUND:
            return None, None
        raise
    status = description.status
    if status == WorkflowExecutionStatus.COMPLETED:
        try:
            outcome = await handle.result()
        except WorkflowFailureError:
            return WorkflowExecutionStatus.FAILED, None
        return status, outcome
    return status, None


async def _count_open_workflows(client: Client) -> int:
    count = 0
    try:
        async for _ in client.list_workflows('ExecutionStatus = "Running"'):
            count += 1
    except NotImplementedError:
        return -1
    except RPCError as error:
        if error.status == RPCStatusCode.UNIMPLEMENTED:
            return -1
        raise
    return count


def _resolve_completed(
    outcome: Any, default_seq: int
) -> tuple[str, str, str | None, int, Mapping[str, Any] | None]:
    """Classify a ``COMPLETED`` workflow outcome safely without letting malformed data crash."""
    if not isinstance(outcome, Mapping):
        return (
            "failed",
            "workflow_completed_invalid_result",
            "workflow completed with invalid result; reconciled",
            default_seq,
            None,
        )
    raw_seq = outcome.get("seq")
    min_seq = (
        max(default_seq, raw_seq)
        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
        else default_seq
    )
    raw_state = outcome.get("state")
    if raw_state is None:
        return "completed", "workflow_completed", None, min_seq, None
    if not isinstance(raw_state, Mapping):
        return (
            "failed",
            "workflow_completed_invalid_result",
            "workflow completed with invalid result; reconciled",
            min_seq,
            None,
        )
    try:
        IncidentResult.from_state(cast("IncidentState", raw_state))
    except (KeyError, TypeError, ValueError):
        return (
            "failed",
            "workflow_completed_invalid_result",
            "workflow completed with invalid result; reconciled",
            min_seq,
            None,
        )
    return "completed", "workflow_completed", None, min_seq, raw_state


async def reconcile(
    store: TaskStateStore,
    client: Client,
    *,
    dry_run: bool = False,
    now: Callable[[], datetime] | None = None,
) -> ReconciliationReport:
    """Reconcile stuck non-terminal tasks in ``store`` against Temporal execution statuses."""
    clock = now or (lambda: datetime.now(UTC))
    active = await store.list_active_tasks()
    cache: dict[str, tuple[WorkflowExecutionStatus | None, Any]] = {}

    still_running = 0
    reconciled_completed = 0
    reconciled_failed = 0
    reconciled_canceled = 0
    skipped_no_workflow = 0
    entries: list[ReconciledTask] = []

    for task, owner in active:
        metadata = from_struct(task.metadata)
        wid = metadata.get(WORKFLOW_METADATA_KEY)
        if not isinstance(wid, str) or not wid:
            skipped_no_workflow += 1
            continue
        if wid not in cache:
            cache[wid] = await _describe_workflow(client, wid)
        status, outcome = cache[wid]
        if status in (
            WorkflowExecutionStatus.RUNNING,
            WorkflowExecutionStatus.CONTINUED_AS_NEW,
        ):
            still_running += 1
            continue

        raw_current_seq = metadata.get(SEQ_METADATA_KEY, 0)
        current_seq = (
            raw_current_seq
            if isinstance(raw_current_seq, int) and not isinstance(raw_current_seq, bool)
            else 0
        )
        prev_state = TaskState.Name(task.status.state)
        ref: TaskRef = {
            "task_id": task.id,
            "context_id": task.context_id,
            "owner": owner,
        }
        min_seq = current_seq + 1
        final_state: Mapping[str, Any] | None = None
        if status == WorkflowExecutionStatus.COMPLETED:
            new_state, reason, text, min_seq, final_state = _resolve_completed(outcome, min_seq)
        elif status == WorkflowExecutionStatus.CANCELED:
            new_state = "canceled"
            reason = "workflow_canceled"
            text = "workflow canceled; reconciled"
        elif status is None:
            new_state = "failed"
            reason = "workflow_not_found"
            text = "workflow not found during reconciliation"
        else:
            status_name = status.name.lower() if hasattr(status, "name") else "closed"
            new_state = "failed"
            reason = f"workflow_{status_name}"
            text = f"workflow {status_name}; reconciled"

        if dry_run:
            applied = False
            counted = True
        else:
            applied = await publish_reconciled(
                store,
                ref,
                min_seq=min_seq,
                state=new_state,
                text=text,
                at=clock().isoformat(),
                workflow_id=wid,
                final=final_state,
            )
            counted = applied

        if counted:
            if new_state == "completed":
                reconciled_completed += 1
            elif new_state == "canceled":
                reconciled_canceled += 1
            else:
                reconciled_failed += 1

        entries.append(
            ReconciledTask(
                task_id=task.id,
                workflow_id=wid,
                previous_state=prev_state,
                new_state=new_state,
                reason=reason,
                applied=applied,
            )
        )

    open_workflows = await _count_open_workflows(client)
    return ReconciliationReport(
        checked_tasks=len(active),
        still_running=still_running,
        reconciled_completed=reconciled_completed,
        reconciled_failed=reconciled_failed,
        reconciled_canceled=reconciled_canceled,
        skipped_no_workflow=skipped_no_workflow,
        open_workflows=open_workflows,
        dry_run=dry_run,
        entries=tuple(entries),
    )


async def _run_cli(dry_run: bool) -> ReconciliationReport:
    backends = Backends.from_env()
    store = backends.store(create_table=False)
    try:
        client = await backends.temporal(lazy=False)
        return await reconcile(store, client, dry_run=dry_run)
    finally:
        await store.engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile stuck diagnosis-agent A2A tasks against Temporal workflow statuses"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Inspect without writing reconciled states"
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON report")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    report = asyncio.run(_run_cli(args.dry_run))
    if args.as_json:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        sys.stdout.write(
            f"reconcile: checked={report.checked_tasks} still_running={report.still_running} "
            f"reconciled={report.reconciled_total} "
            f"(completed={report.reconciled_completed}, failed={report.reconciled_failed}, "
            f"canceled={report.reconciled_canceled}) "
            f"open_workflows={report.open_workflows} dry_run={report.dry_run}\n"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entrypoint
    raise SystemExit(main())
