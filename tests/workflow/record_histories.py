"""Record the review histories ``test_replay.py`` replays; rerun after a deliberate change.

    uv run --frozen python -m tests.workflow.record_histories

Runs ``IncidentResponseWorkflow`` on the time-skipping test server with the in-process doubles
(comms and ops) and writes each history of the human-review path (PR 7) as JSON to
``tests/workflow/histories/hitl-*.json``: everything approved, an edit, everything rejected,
decisions in two parts, a review that expires after its reminder and escalation, and a stale
submission the validator refuses (it leaves no trace) before the real one. The other histories
were recorded by the code of PR 6 (b010b8a) and are frozen: they are runs started before the
review existed, and they must keep replaying through ``workflow.patched``; never re-record them.
Commit the result: a workflow change that no longer replays these histories would break
incidents in flight, so it needs ``workflow.patched`` (see ADR-0005) instead.
"""

import asyncio
import json
import tempfile
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from temporalio.testing import WorkflowEnvironment

from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused, TemporalRunner
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps, scenario
from tests.support.temporal import (
    APPROVER,
    decide_all,
    env_now,
    request_for,
    review_of,
    running_worker,
    sqlite_store,
    start_environment,
    task_ref,
)

HISTORIES = Path(__file__).resolve().parent / "histories"
R1 = "renfe-r1-infrastructure"

type Steer = Callable[[WorkflowEnvironment, TemporalRunner, str, dict[str, Any]], Awaitable[None]]


async def _approve_all(
    env: WorkflowEnvironment, runner: TemporalRunner, wid: str, review: Any
) -> None:
    await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))


async def _edit(env: WorkflowEnvironment, runner: TemporalRunner, wid: str, review: Any) -> None:
    now = await env_now(env)
    first, *rest = review["actions"]
    edited = {**first["payload"], "title": f"{first['payload']['title'][:100]} (revisat)"}
    item = {
        "review": {"action_id": first["action_id"], "decision": "edit", "edited_payload": edited},
        "approval": APPROVER.approve(review, first, edited, now=now),
    }
    others = decide_all({**review, "actions": rest}, "approve", now=now)["decisions"]
    await runner.review(wid, {"review_id": review["review_id"], "decisions": [item, *others]})


async def _reject(env: WorkflowEnvironment, runner: TemporalRunner, wid: str, review: Any) -> None:
    await runner.review(wid, decide_all(review, now=await env_now(env)))


async def _partial(env: WorkflowEnvironment, runner: TemporalRunner, wid: str, review: Any) -> None:
    *notices, ticket = review["actions"]
    await runner.review(
        wid, decide_all({**review, "actions": [ticket]}, "approve", now=await env_now(env))
    )
    await runner.review(wid, decide_all({**review, "actions": notices}, now=await env_now(env)))


async def _expire(
    env: WorkflowEnvironment, _runner: TemporalRunner, _wid: str, _review: Any
) -> None:
    await env.sleep(timedelta(hours=4))  # WARNING: remind at 15 min, escalate at 45, cancel at 180


async def _stale(env: WorkflowEnvironment, runner: TemporalRunner, wid: str, review: Any) -> None:
    stale = {**decide_all(review, now=await env_now(env)), "review_id": "rev-0000000000000000-1"}
    try:
        await runner.review(wid, stale)
    except ReviewRefused as refused:
        if refused.code != "review_stale":
            raise
    else:
        raise RuntimeError("a stale submission was accepted")
    await _reject(env, runner, wid, review)


VARIANTS: dict[str, Steer] = {
    "approve-all": _approve_all,
    "edit": _edit,
    "reject": _reject,
    "partial": _partial,
    "expiry": _expire,
    "stale-submission": _stale,
}


async def _record(
    env: WorkflowEnvironment, store: TaskStateStore, variant: str, steer: Steer
) -> Path:
    name = f"hitl-{variant}"
    deps = make_deps(FakeComms(), ops=FakeOps())
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=name)
    incident = {**scenario(R1)["incident"]}
    incident["incident_id"] += f":{name}"
    ref = task_ref(f"task-{name}")
    async with running_worker(env.client, deps, store, task_queue=name):
        wid = await runner.start(request_for(incident), ref)
        await steer(env, runner, wid, await review_of(store, ref["task_id"]))
        handle = env.client.get_workflow_handle(wid)
        await handle.result()
        history = await handle.fetch_history()
    path = HISTORIES / f"{name}.json"
    document = {"workflow_id": wid, "history": json.loads(history.to_json())}
    path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    return path


async def record(directory: Path) -> list[Path]:
    written: list[Path] = []
    async with await start_environment() as env:
        store = await sqlite_store(directory)
        for variant, steer in VARIANTS.items():
            written.append(await _record(env, store, variant, steer))
        await store.engine.dispose()
    return written


def main() -> None:
    HISTORIES.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        for path in asyncio.run(record(Path(directory))):
            print(f"recorded {path.relative_to(HISTORIES.parents[2])}")  # noqa: T201


if __name__ == "__main__":
    main()
