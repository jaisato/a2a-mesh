"""What the A2A server and the worker both reach: Temporal and the task-state database."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

from temporalio.client import Client

from a2a_mesh.diagnosis.task_state import TaskStateStore, database_engine
from a2a_mesh.telemetry.temporal import MeshTracingInterceptor

__all__ = ["Backends"]


@dataclass(frozen=True, slots=True)
class Backends:
    temporal_address: str
    temporal_namespace: str
    db_url: str  # without the password, which comes apart (MESH_DIAGNOSIS_DB_PASSWORD)
    db_password: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Backends":
        values = os.environ if env is None else env
        password = values.get("MESH_DIAGNOSIS_DB_PASSWORD")
        if not password:
            raise ValueError("MESH_DIAGNOSIS_DB_PASSWORD is required for the task-state database")
        return cls(
            values.get("MESH_TEMPORAL_ADDRESS", "temporal:7233"),
            values.get("MESH_TEMPORAL_NAMESPACE", "default"),
            values.get(
                "MESH_DIAGNOSIS_DB_URL",
                "postgresql+asyncpg://mesh_diagnosis@postgres:5432/mesh_diagnosis",
            ),
            password,
        )

    async def temporal(self) -> Client:
        """A client that connects on first use, so wiring never waits for the server."""
        return await Client.connect(
            self.temporal_address,
            namespace=self.temporal_namespace,
            lazy=True,
            interceptors=[MeshTracingInterceptor()],  # the W3C context rides every start
        )

    def store(self, *, create_table: bool) -> TaskStateStore:
        """The task store; only the A2A server creates the table (the worker only writes rows)."""
        return TaskStateStore(
            database_engine(self.db_url, self.db_password), create_table=create_table
        )
