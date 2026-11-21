"""Replay determinism: the committed histories must replay against the current workflow code."""

import json

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from a2a_mesh.diagnosis.workflow import IncidentResponseWorkflow
from tests.workflow.record_histories import HISTORIES

PATHS = sorted(HISTORIES.glob("*.json"))
DOCUMENTS = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in PATHS}


def test_there_is_a_history_per_scenario_and_one_with_an_attached_task() -> None:
    assert len(PATHS) == 6
    assert any(path.stem.endswith("-attached") for path in PATHS)


@pytest.mark.anyio
@pytest.mark.parametrize("name", sorted(DOCUMENTS))
async def test_recorded_histories_replay_deterministically(name: str) -> None:
    document = DOCUMENTS[name]
    history = WorkflowHistory.from_json(document["workflow_id"], document["history"])
    result = await Replayer(workflows=[IncidentResponseWorkflow]).replay_workflow(history)
    assert result.replay_failure is None
