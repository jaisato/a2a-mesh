"""The diagnosis worker's settings and its production guards (fake LLM, fault points)."""

from pathlib import Path

import pytest

from a2a_mesh.diagnosis.activities import FAULT_POINTS, fault_point
from a2a_mesh.diagnosis.worker import WorkerSettings, build_deps
from a2a_mesh.security import ProductionGuardError

DB = {"MESH_DIAGNOSIS_DB_PASSWORD": "p"}


def test_settings_default_to_the_compose_services() -> None:
    settings = WorkerSettings.from_env(DB)
    assert (settings.mcp_url, settings.port, settings.fault) == (
        "http://mesh-tools:8080/mcp",
        8080,
        None,
    )
    assert settings.backends.temporal_address == "temporal:7233"


@pytest.mark.parametrize("env", [{}, {"MESH_ENV": "production"}, {"MESH_ENV": "staging"}])
def test_a_fault_point_is_refused_outside_local_and_test(env: dict[str, str]) -> None:
    with pytest.raises(ProductionGuardError, match=r"MESH_FAULT_POINT=worker\.after:diagnose"):
        WorkerSettings.from_env({**DB, **env, "MESH_FAULT_POINT": "worker.after:diagnose"})


@pytest.mark.parametrize("environment", ["local", "test"])
def test_every_fault_point_is_accepted_in_local_and_test(environment: str) -> None:
    for point in sorted(FAULT_POINTS):
        assert fault_point({"MESH_ENV": environment, "MESH_FAULT_POINT": point}) == point
    assert fault_point({"MESH_ENV": environment, "MESH_FAULT_POINT": ""}) is None


def test_an_unknown_fault_point_is_refused() -> None:
    with pytest.raises(ValueError, match="MESH_FAULT_POINT must be one of"):
        fault_point({"MESH_ENV": "test", "MESH_FAULT_POINT": "worker.after:everything"})


def test_production_refuses_the_fake_llm_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MESH_ENV", raising=False)
    monkeypatch.setenv("MESH_LLM_PROVIDER", "fake")
    with pytest.raises(
        ValueError, match="MESH_LLM_PROVIDER=fake is refused when MESH_ENV is production"
    ):
        build_deps(WorkerSettings.from_env(DB))


def test_the_worker_wires_the_graph_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust = tmp_path / "trust.json"
    trust.write_text('{"comms-agent": []}', encoding="utf-8")
    monkeypatch.setenv("MESH_TRUST_FILE", str(trust))
    monkeypatch.setenv("MESH_LLM_PROVIDER", "fake")
    monkeypatch.setenv("MESH_ENV", "test")
    deps = build_deps(WorkerSettings.from_env(DB))
    assert deps.llm.provider == "fake"
    assert deps.policy.is_requestable("draft_notice")
