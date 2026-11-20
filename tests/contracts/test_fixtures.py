"""Cross-language contract suite: the Java and Go suites make the same assertions on the same files.

Every valid fixture is accepted, every invalid one is rejected, every contract has enough of both,
every hash fixture's payload canonicalises (RFC 8785) to the recorded SHA-256, and every hash
fixture marked ``"expect": "reject"`` is refused: its canonical form would not identify it exactly.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.contracts import (
    CanonicalizationError,
    ContractError,
    canonical_sha256,
    loads_exact,
    validate,
)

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


HASHES = sorted((FIXTURES / "hash").glob("*.json"))
REJECTED = [path for path in HASHES if _load(path).get("expect") == "reject"]


def test_every_hash_fixture_expects_a_hash_or_a_rejection() -> None:
    for path in HASHES:
        fixture = _load(path)
        assert ("sha256" in fixture) != (fixture.get("expect") == "reject"), path.name
    assert len(REJECTED) >= 5


@pytest.mark.parametrize("path", [path for path in HASHES if path not in REJECTED], ids=str)
def test_hash_fixture_matches_jcs_sha256(path: Path) -> None:
    payload = loads_exact(path.read_text(encoding="utf-8"))["payload"]

    assert canonical_sha256(payload) == _load(path)["sha256"]


@pytest.mark.parametrize("path", REJECTED, ids=str)
def test_hash_fixture_that_cannot_be_hashed_exactly_is_refused(path: Path) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_sha256(loads_exact(path.read_text(encoding="utf-8"))["payload"])
