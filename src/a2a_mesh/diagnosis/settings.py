"""What the A2A server and the worker both reach: Temporal and the task-state database."""

import dataclasses
import os
from collections.abc import Mapping
from dataclasses import dataclass

from temporalio.client import Client
from temporalio.converter import DataConverter

from a2a_mesh.diagnosis.task_state import TaskStateStore, database_engine
from a2a_mesh.security.temporal_codec import AesGcmPayloadCodec, codec_from_env
from a2a_mesh.telemetry.temporal import MeshTracingInterceptor

__all__ = ["Backends"]


@dataclass(frozen=True, slots=True)
class Backends:
    temporal_address: str
    temporal_namespace: str
    db_url: str  # without the password, which comes apart (MESH_DIAGNOSIS_DB_PASSWORD)
    db_password: str
    payload_codec: AesGcmPayloadCodec | None = None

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
            codec_from_env(values),
        )

    def data_converter(self) -> DataConverter:
        """The Temporal DataConverter, with AES-256-GCM payload encryption when configured."""
        if self.payload_codec is None:
            return DataConverter.default
        return dataclasses.replace(DataConverter.default, payload_codec=self.payload_codec)

    async def temporal(self, *, lazy: bool = True) -> Client:
        """A Temporal client (lazy by default so server wiring never waits for Temporal)."""
        return await Client.connect(
            self.temporal_address,
            namespace=self.temporal_namespace,
            data_converter=self.data_converter(),
            lazy=lazy,
            interceptors=[MeshTracingInterceptor()],  # the W3C context rides every start
        )

    def store(self, *, create_table: bool) -> TaskStateStore:
        """The task store; only the A2A server creates the table (the worker only writes rows)."""
        return TaskStateStore(
            database_engine(self.db_url, self.db_password), create_table=create_table
        )
