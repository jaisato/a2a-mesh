"""Record the workflow histories ``test_replay.py`` replays; rerun after a deliberate change.

    uv run --frozen python -m tests.workflow.record_histories

Runs ``IncidentResponseWorkflow`` on the time-skipping test server with the in-process doubles
and writes each history as JSON to ``tests/workflow/histories/``: every eval scenario (two
actions, one delegated and one pending, in several of them), a plan with no actions (plan ->
report), a second A2A task attached before the run starts and another attached mid-run, a run
failed by a contract error and a cancelled run. Commit the result: a workflow change that no
longer replays these histories would break incidents in flight, so it needs ``workflow.patched``
(see ADR-0005) instead.
"""

import asyncio
import contextlib
import copy
import json
import tempfile
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import Field
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.llm import ScriptedChatModel, load_scripts
from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis.graph import GraphDeps
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.policies import load_policy
from tests.support.fake_comms import FakeComms
from tests.support.graph import SCENARIOS, SCRIPTS, make_deps, scenario
from tests.support.temporal import (
    request_for,
    running_worker,
    sqlite_store,
    start_environment,
    task_ref,
    wait_for,
)

HISTORIES = Path(__file__).resolve().parent / "histories"
R1 = "renfe-r1-infrastructure"


class GatedModel(ScriptedChatModel):
    """The scripted model, holding ``plan_actions`` until ``gate`` opens (for a mid-run attach)."""

    gate: threading.Event = Field(default_factory=threading.Event)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        metadata = run_manager.metadata if run_manager is not None else {}
        if metadata.get("mesh_node") == "plan_actions":
            self.gate.wait(30)
        return super()._generate(messages, stop, run_manager, **kwargs)


def _incident(name: str, suffix: str = "") -> dict[str, Any]:
    incident: dict[str, Any] = dict(scenario(name)["incident"])
    if suffix:
        incident["incident_id"] += f":{suffix}"
    return incident


type Steer = Callable[[TemporalRunner, str, dict[str, Any]], Awaitable[None]]


async def _record(
    env: WorkflowEnvironment,
    store: TaskStateStore,
    name: str,
    incident: dict[str, Any],
    deps: GraphDeps,
    *,
    fault: str | None = None,
    before: Steer | None = None,
    during: Steer | None = None,
) -> Path:
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=name)
    request, first = request_for(incident), task_ref(f"task-{name}")
    wid = await runner.start(request, first)
    if before is not None:
        await before(runner, first["task_id"], request)
    async with running_worker(env.client, deps, store, fault=fault, task_queue=name):
        if during is not None:
            await during(runner, first["task_id"], request)
        handle = env.client.get_workflow_handle(wid)
        with contextlib.suppress(WorkflowFailureError):  # failed and cancelled runs count too
            await handle.result()
        history = await handle.fetch_history()
    path = HISTORIES / f"{name}.json"
    document = {"workflow_id": wid, "history": json.loads(history.to_json())}
    path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    return path


async def _attach_second(runner: TemporalRunner, task_id: str, request: dict[str, Any]) -> None:
    await runner.start(request, task_ref(f"{task_id}-second"))


def _broken_policy() -> Any:
    policy = load_policy()

    def broken(actions: Any) -> Any:  # noqa: ARG001 - a node bug: the contract error escapes
        validate("action-plan.v1", {})

    policy.filter_actions = broken  # type: ignore[method-assign]
    return policy


async def record(directory: Path) -> list[Path]:
    written: list[Path] = []
    async with await start_environment() as env:
        store = await sqlite_store(directory)
        for name in sorted(path.stem for path in SCENARIOS.glob("*.json")):
            written.append(await _record(env, store, name, _incident(name), make_deps(FakeComms())))

        attached = _incident(R1, "attached")
        written.append(
            await _record(
                env,
                store,
                f"{R1}-attached",
                attached,
                make_deps(FakeComms()),
                before=_attach_second,
            )
        )

        gated = GatedModel(scripts=load_scripts(SCRIPTS))

        async def attach_mid_run(runner: TemporalRunner, task_id: str, request: Any) -> None:
            await wait_for(store, task_id, "diagnose finished")
            await _attach_second(runner, task_id, request)
            gated.gate.set()

        written.append(
            await _record(
                env,
                store,
                f"{R1}-attached-mid-run",
                _incident(R1, "mid-run"),
                make_deps(FakeComms(), model=gated),
                during=attach_mid_run,
            )
        )

        scripts = load_scripts(SCRIPTS)
        no_actions = copy.deepcopy(scripts[scenario(R1)["incident"]["incident_id"]])
        no_actions["turns"]["plan_actions"] = [{"json": {"actions": []}}]
        incident = _incident(R1, "no-actions")
        scripts[incident["incident_id"]] = no_actions
        model = ScriptedChatModel(scripts=scripts)
        written.append(
            await _record(
                env, store, f"{R1}-no-actions", incident, make_deps(FakeComms(), model=model)
            )
        )

        deps = make_deps(FakeComms(), policy=_broken_policy())
        written.append(await _record(env, store, f"{R1}-failed", _incident(R1, "failed"), deps))

        async def cancel_after_diagnose(_runner: TemporalRunner, task_id: str, req: Any) -> None:
            await wait_for(store, task_id, "diagnose finished")
            wid = workflow_id(req["incident"]["incident_id"])
            await env.client.get_workflow_handle(wid).cancel()

        written.append(
            await _record(
                env,
                store,
                f"{R1}-canceled",
                _incident(R1, "canceled"),
                make_deps(FakeComms()),
                fault="worker.after:diagnose",
                during=cancel_after_diagnose,
            )
        )
        await store.engine.dispose()
    return written


def main() -> None:
    HISTORIES.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        for path in asyncio.run(record(Path(directory))):
            print(f"recorded {path.relative_to(HISTORIES.parents[2])}")  # noqa: T201


if __name__ == "__main__":
    main()
