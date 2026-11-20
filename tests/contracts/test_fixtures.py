"""Cross-language contract suite: the Java and Go suites make the same assertions on the same files.

Every valid fixture is accepted, every invalid one is rejected, every contract has enough of both,
and every hash fixture's payload canonicalises (RFC 8785) to the recorded SHA-256.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.contracts import ContractError, canonical_sha256, validate

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
FIXTURES = CONTRACTS / "fixtures"
NAMES = sorted(path.name.removesuffix(".schema.json") for path in CONTRACTS.glob("*.schema.json"))


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _cases(pattern: str) -> list[Any]:
    return [
        pytest.param(path, id=str(path.relative_to(FIXTURES)))
        for path in sorted(FIXTURES.glob(pattern))
    ]


@pytest.mark.parametrize("path", _cases("*/valid/*.json"))
def test_valid_fixture_is_accepted(path: Path) -> None:
    validate(path.parent.parent.name, _load(path))


@pytest.mark.parametrize("path", _cases("*/invalid/*.json"))
def test_invalid_fixture_is_rejected(path: Path) -> None:
    with pytest.raises(ContractError):
        validate(path.parent.parent.name, _load(path))


@pytest.mark.parametrize("name", NAMES)
def test_every_contract_has_enough_fixtures(name: str) -> None:
    assert len(list((FIXTURES / name / "valid").glob("*.json"))) >= 3
    assert len(list((FIXTURES / name / "invalid").glob("*.json"))) >= 5


def test_every_fixture_directory_names_a_contract() -> None:
    directories = {path.name for path in FIXTURES.iterdir() if path.is_dir()}
    assert directories == {*NAMES, "hash"}


@pytest.mark.parametrize("path", _cases("hash/*.json"))
def test_hash_fixture_matches_jcs_sha256(path: Path) -> None:
    fixture = _load(path)
    assert canonical_sha256(fixture["payload"]) == fixture["sha256"]
