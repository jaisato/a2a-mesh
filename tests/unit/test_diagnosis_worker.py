"""The diagnosis worker's settings and its production guards (fake LLM, fault points, test
approver keys and review timers)."""

import json
from pathlib import Path

import pytest

from a2a_mesh.diagnosis.activities import FAULT_POINTS, fault_point
from a2a_mesh.diagnosis.worker import WorkerSettings, approver_jwks, build_deps, review_timers
from a2a_mesh.security import ProductionGuardError
from tests.support.approvals import TestApprover

APPROVER = TestApprover()
DB = {
    "MESH_DIAGNOSIS_DB_PASSWORD": "p",
    "MESH_TEMPORAL_CODEC_KEY": "a" * 64,
    "MESH_OIDC_TOKEN_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
    "MESH_OAUTH_CLIENT_SECRET": "worker-secret",
}


@pytest.fixture(autouse=True)
def _production_jwks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test's DB settings pin a JWKS with no test marker, as production would."""
    path = tmp_path / "console-approver.jwks.json"
    path.write_text(json.dumps({"keys": [APPROVER.jwk]}), encoding="utf-8")
    monkeypatch.setitem(DB, "MESH_APPROVAL_JWKS_FILE", str(path))


def test_settings_default_to_the_compose_services() -> None:
    settings = WorkerSettings.from_env(DB)
    assert (settings.mcp_url, settings.port, settings.fault) == (
        "http://mesh-tools:8080/mcp",
        8080,
        None,
    )
    assert settings.backends.temporal_address == "temporal:7233"
    assert settings.backends.payload_codec is not None
    assert settings.oauth_client_id == "diagnosis-worker"

    # Production refuses missing OAuth client credentials or mismatched URL/secret.
    with pytest.raises(ValueError, match="MESH_OIDC_TOKEN_URL"):
        WorkerSettings.from_env(
            {
                k: v
                for k, v in DB.items()
                if k not in {"MESH_OIDC_TOKEN_URL", "MESH_OAUTH_CLIENT_SECRET"}
            }
        )
    with pytest.raises(ValueError, match="configured together"):
        WorkerSettings.from_env({**DB, "MESH_ENV": "test", "MESH_OAUTH_CLIENT_SECRET": ""})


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


def test_the_approver_jwks_is_required_and_pinned(tmp_path: Path) -> None:
    assert WorkerSettings.from_env(DB).approver_jwks == {"keys": [APPROVER.jwk]}
    with pytest.raises(ValueError, match="MESH_APPROVAL_JWKS_FILE is required"):
        approver_jwks({})
    bad = tmp_path / "bad.json"
    for content, what in (("{", "JSONDecodeError"), ('{"keys": []}', "no keys")):
        bad.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=f"not a usable JWKS: {what}"):
            approver_jwks({"MESH_APPROVAL_JWKS_FILE": str(bad)})
    with pytest.raises(ValueError, match=r"not a usable JWKS: FileNotFoundError"):
        approver_jwks({"MESH_APPROVAL_JWKS_FILE": str(tmp_path / "missing.json")})


@pytest.mark.parametrize(
    ("name", "marked"),
    [("console.jwks.json", True), ("approver-test.jwks.json", True), ("approver-test.json", False)],
)
def test_a_test_approver_key_starts_only_in_local_and_test(
    tmp_path: Path, name: str, marked: bool
) -> None:
    path = tmp_path / name
    path.write_text(json.dumps(APPROVER.jwks if marked else {"keys": [APPROVER.jwk]}), "utf-8")
    env = {"MESH_APPROVAL_JWKS_FILE": str(path)}
    with pytest.raises(ProductionGuardError, match="test approver key"):
        approver_jwks(env)
    assert approver_jwks({**env, "MESH_ENV": "test"})["keys"][0]["kid"] == APPROVER.jwk["kid"]


def test_combined_local_jwks_is_refused_in_production_and_console_only_is_accepted(
    tmp_path: Path,
) -> None:
    console_approver = TestApprover()
    combined = tmp_path / "approver-local.jwks.json"
    combined.write_text(
        json.dumps({"keys": [console_approver.jwk, {**APPROVER.jwk, "mesh_test_only": True}]}),
        "utf-8",
    )
    console_only = tmp_path / "console-approver.jwks.json"
    console_only.write_text(json.dumps({"keys": [console_approver.jwk]}), "utf-8")

    with pytest.raises(ProductionGuardError, match="test approver key"):
        approver_jwks({"MESH_APPROVAL_JWKS_FILE": str(combined)})
    loaded_local = approver_jwks({"MESH_APPROVAL_JWKS_FILE": str(combined), "MESH_ENV": "local"})
    assert len(loaded_local["keys"]) == 2
    loaded_prod = approver_jwks({"MESH_APPROVAL_JWKS_FILE": str(console_only)})
    assert [k["kid"] for k in loaded_prod["keys"]] == [console_approver.jwk["kid"]]


def test_review_timers_can_be_shortened_in_local_and_test_only() -> None:
    assert review_timers({}) is None
    assert review_timers({"MESH_ENV": "local", "MESH_REVIEW_TIMERS_SECONDS": "4,8,16"}) == (
        4,
        8,
        16,
    )
    with pytest.raises(ProductionGuardError, match="MESH_REVIEW_TIMERS_SECONDS=4,8,16"):
        review_timers({"MESH_REVIEW_TIMERS_SECONDS": "4,8,16"})
    for value in ("4,8", "a,b,c", "8,4,16", "0,4,8", "4,4,8"):
        with pytest.raises(ValueError, match="MESH_REVIEW_TIMERS_SECONDS must"):
            review_timers({"MESH_ENV": "test", "MESH_REVIEW_TIMERS_SECONDS": value})
