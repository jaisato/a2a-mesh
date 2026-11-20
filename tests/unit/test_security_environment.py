import pytest

from a2a_mesh.security import ProductionGuardError, mesh_env, require_test_env


def test_unset_or_empty_mesh_env_means_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MESH_ENV", raising=False)
    assert mesh_env() == "production"
    assert mesh_env({"MESH_ENV": ""}) == "production"
    assert mesh_env({"MESH_ENV": "local"}) == "local"


@pytest.mark.parametrize("value", ["local", "test"])
def test_test_only_features_run_in_local_and_test(value: str) -> None:
    require_test_env("the fake", {"MESH_ENV": value})


@pytest.mark.parametrize("value", ["production", "prod", "LOCAL", "staging"])
def test_test_only_features_are_refused_elsewhere(value: str) -> None:
    with pytest.raises(ProductionGuardError, match=f"the fake is refused when MESH_ENV is {value}"):
        require_test_env("the fake", {"MESH_ENV": value})
