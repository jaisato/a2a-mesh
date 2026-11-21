"""Cross-language contract suite: the Java and Go suites make the same assertions on the same files.

Every valid fixture is accepted, every invalid one is rejected, every contract has enough of both,
every hash fixture's payload canonicalises (RFC 8785) to the recorded SHA-256, and every hash
fixture marked ``"expect": "reject"`` is refused: its canonical form would not identify it exactly.
Contract fixtures go through the strict parser first, as untrusted JSON does at every A2A boundary;
``json/`` holds raw documents (some deliberately not UTF-8) for the parser limits.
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
    validate_json,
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


@pytest.mark.parametrize("path", _cases("*.v[0-9]*/valid/*.json"))
def test_valid_fixture_is_accepted(path: Path) -> None:
    validate_json(path.parent.parent.name, path.read_bytes())


@pytest.mark.parametrize("path", _cases("*.v[0-9]*/invalid/*.json"))
def test_invalid_fixture_is_rejected(path: Path) -> None:
    with pytest.raises(ContractError):
        validate_json(path.parent.parent.name, path.read_bytes())


@pytest.mark.parametrize("path", _cases("json/valid/*.json"))
def test_document_within_the_parser_rules_is_accepted(path: Path) -> None:
    assert len(canonical_sha256(loads_exact(path.read_bytes()))) == 64


@pytest.mark.parametrize("path", _cases("json/invalid/*.json"))
def test_document_breaking_a_parser_rule_is_refused(path: Path) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_sha256(loads_exact(path.read_bytes()))


@pytest.mark.parametrize("name", NAMES)
def test_every_contract_has_enough_fixtures(name: str) -> None:
    assert len(list((FIXTURES / name / "valid").glob("*.json"))) >= 3
    assert len(list((FIXTURES / name / "invalid").glob("*.json"))) >= 5


# Fixture directories that are not a contract: hash vectors, parser rules, the Agent Card signing
# interop vectors (PR 4) and the approval-token vector (PR 8): the contract suites do not read them.
NOT_CONTRACTS = {"hash", "json", "agent-card-signing", "approval-signing"}


def test_every_fixture_directory_names_a_contract() -> None:
    directories = {path.name for path in FIXTURES.iterdir() if path.is_dir()}
    assert directories == {*NAMES, *NOT_CONTRACTS}


HASHES = sorted((FIXTURES / "hash").glob("*.json"))
REJECTED = [path for path in HASHES if _load(path).get("expect") == "reject"]


def test_every_hash_fixture_expects_a_hash_or_a_rejection() -> None:
    for path in HASHES:
        fixture = _load(path)
        assert ("sha256" in fixture) != (fixture.get("expect") == "reject"), path.name
    assert len(REJECTED) >= 5


@pytest.mark.parametrize("path", [path for path in HASHES if path not in REJECTED], ids=str)
def test_hash_fixture_matches_jcs_sha256(path: Path) -> None:
    payload = loads_exact(path.read_bytes())["payload"]

    assert canonical_sha256(payload) == _load(path)["sha256"]


@pytest.mark.parametrize("path", REJECTED, ids=str)
def test_hash_fixture_that_cannot_be_hashed_exactly_is_refused(path: Path) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_sha256(loads_exact(path.read_bytes())["payload"])
