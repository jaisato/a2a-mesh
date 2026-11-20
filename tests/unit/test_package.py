import importlib
import importlib.metadata
import tomllib
from pathlib import Path

import pytest

import a2a_mesh

ROOT = Path(__file__).resolve().parents[2]

PLANNED_SUBPACKAGES = (
    "adapters",
    "console",
    "contracts",
    "diagnosis",
    "policies",
    "registry",
    "security",
    "telemetry",
    "tools",
)


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        version = tomllib.load(handle)["project"]["version"]
    assert isinstance(version, str)
    return version


def test_version_comes_from_installed_distribution_metadata() -> None:
    assert a2a_mesh.version() == _project_version()
    assert a2a_mesh.__version__ == a2a_mesh.version()


def test_version_falls_back_when_distribution_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)

    assert a2a_mesh.version() == a2a_mesh.UNKNOWN_VERSION


@pytest.mark.parametrize("name", PLANNED_SUBPACKAGES)
def test_planned_subpackage_documents_its_responsibility(name: str) -> None:
    module = importlib.import_module(f"a2a_mesh.{name}")

    assert module.__doc__ is not None
    assert len(module.__doc__.strip()) > 20


def test_package_ships_type_information() -> None:
    assert (ROOT / "src" / "a2a_mesh" / "py.typed").is_file()
