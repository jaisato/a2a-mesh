"""Record the workflow histories ``test_replay.py`` replays; rerun after a deliberate change.

    uv run --frozen python -m tests.workflow.record_histories

Runs every eval scenario through ``IncidentResponseWorkflow`` on the time-skipping test server with
the in-process doubles (one of them with a second A2A task attached by signal) and writes each
history as JSON to ``tests/workflow/histories/``. Commit the result: a workflow change that no
longer replays these histories would break incidents in flight, so it needs versioning instead.
"""

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from tests.support.fake_comms import FakeComms
from tests.support.graph import SCENARIOS, make_deps, scenario
from tests.support.temporal import (
    request_for,
    running_worker,
    sqlite_store,
    start_environment,
    task_ref,
)

HISTORIES = Path(__file__).resolve().parent / "histories"


async def record(directory: Path) -> list[Path]:
    written: list[Path] = []
    async with await start_environment() as env:
        store = await sqlite_store(directory)
        names = sorted(path.stem for path in SCENARIOS.glob("*.json"))
        for name in [*names, "renfe-r1-infrastructure"]:
            attached = name in {p.stem for p in written}
            incident: dict[str, Any] = dict(scenario(name)["incident"])
            if attached:
                incident["incident_id"] += ":attached"
            deps = make_deps(FakeComms())
            runner = TemporalRunner(env.client, store, deps.policy, task_queue=name)
            wid = await runner.start(request_for(incident), task_ref(f"task-{name}"))
            if attached:
                await runner.start(request_for(incident), task_ref(f"task-{name}-second"))
            async with running_worker(env.client, deps, store, task_queue=name):
                handle = env.client.get_workflow_handle(wid)
                await handle.result()
                history = await handle.fetch_history()
            path = HISTORIES / f"{name}{'-attached' if attached else ''}.json"
            document = {"workflow_id": wid, "history": json.loads(history.to_json())}
            path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
            written.append(path)
    return written


def main() -> None:
    HISTORIES.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        for path in asyncio.run(record(Path(directory))):
            print(f"recorded {path.relative_to(HISTORIES.parents[2])}")  # noqa: T201


if __name__ == "__main__":
    main()
