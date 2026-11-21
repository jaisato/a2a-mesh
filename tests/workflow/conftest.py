"""One Temporal time-skipping test server for the whole workflow suite."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.diagnosis.task_state import TaskStateStore
from tests.support.temporal import sqlite_store, start_environment


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await start_environment()
    yield environment
    await environment.shutdown()


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[TaskStateStore]:
    task_store = await sqlite_store(tmp_path)
    yield task_store
    await task_store.engine.dispose()
