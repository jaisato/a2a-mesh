"""Replay determinism: the committed histories must replay against the current workflow code."""

import json

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from a2a_mesh.diagnosis.worker import workflow_runner
from a2a_mesh.diagnosis.workflow import IncidentResponseWorkflow
from tests.workflow.record_histories import HISTORIES, VARIANTS

PATHS = sorted(HISTORIES.glob("*.json"))
DOCUMENTS = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in PATHS}


def test_the_histories_cover_every_path_of_the_workflow() -> None:
    """PR 6 (frozen, before the review): each scenario, plan -> report, attach before and mid-run,
    contract failure, cancellation. PR 7: approve all, edit, reject, partial, expiry, stale."""
    pr6 = {"attached", "attached-mid-run", "no-actions", "failed", "canceled"}
    pr7 = set(VARIANTS)
    assert {f"renfe-r1-infrastructure-{v}" for v in pr6} <= set(DOCUMENTS)
    assert {f"hitl-{v}" for v in pr7} <= set(DOCUMENTS)
    assert pr7 == {"approve-all", "edit", "reject", "partial", "expiry", "stale-submission"}
    assert len(DOCUMENTS) == 5 + len(pr6) + len(pr7)


@pytest.mark.anyio
@pytest.mark.parametrize("name", sorted(DOCUMENTS))
async def test_recorded_histories_replay_deterministically(name: str) -> None:
    document = DOCUMENTS[name]
    history = WorkflowHistory.from_json(document["workflow_id"], document["history"])
    replayer = Replayer(workflows=[IncidentResponseWorkflow], workflow_runner=workflow_runner())
    result = await replayer.replay_workflow(history)
    assert result.replay_failure is None
