"""Load the JSON Schema contracts and validate instances against them.

The schemas in ``contracts/`` are the single source of truth: this module compiles them as they
are, resolving every cross-file ``$ref`` from the local registry (never from the network).
"""

import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError, validators
from jsonschema.protocols import Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from a2a_mesh.contracts.canonical import CanonicalizationError, loads_exact

__all__ = [
    "BASE_URI",
    "CONTRACTS_DIR_ENV",
    "ContractError",
    "Contracts",
    "Violation",
    "contracts_dir",
    "default_contracts",
    "validate",
    "validate_json",
]

BASE_URI = "https://mesh.jasato.com/contracts/"
CONTRACTS_DIR_ENV = "MESH_CONTRACTS_DIR"
_SUFFIX = ".schema.json"


@dataclass(frozen=True, slots=True, order=True)
class Violation:
    """A broken rule: where (RFC 6901 pointer, "" is the root) and which keyword."""

    pointer: str
    keyword: str


class ContractError(ValueError):
    """An instance broke a contract. The message never echoes instance values (untrusted)."""

    def __init__(self, contract: str, violations: Sequence[Violation]) -> None:
        self.contract = contract
        self.violations = tuple(violations)
        detail = "; ".join(f"{item.pointer or '/'}: {item.keyword}" for item in self.violations)
        super().__init__(f"{contract} rejected: {detail}")


@cache
def _compile(pattern: str) -> re.Pattern[str]:
    # JSON Schema regexes are ECMA-262, where "$" never matches before a final "\n"; Python's does,
    # so "R2N\n" would pass here and fail in Go and Java. Every contract pattern ends with its only
    # "$" (tests/contracts/test_schema_rules.py), so rewriting that one anchor is enough.
    return re.compile(pattern[:-1] + r"\Z" if pattern.endswith("$") else pattern)


def _pattern(
    _validator: Validator, pattern: str, instance: object, _schema: Mapping[str, Any]
) -> Iterator[ValidationError]:
    if isinstance(instance, str) and not _compile(pattern).search(instance):
        yield ValidationError(f"does not match {pattern!r}")


# The stubs leave extend() unannotated; the result is a Draft 2020-12 validator class.
_Validator: type[Validator] = validators.extend(  # type: ignore[no-untyped-call]
    Draft202012Validator, {"pattern": _pattern}
)


def _pointer(path: Iterable[str | int]) -> str:
    return "".join("/" + str(token).replace("~", "~0").replace("/", "~1") for token in path)


class Contracts:
    """Every ``*.schema.json`` of a directory, checked and compiled once, named without suffix."""

    def __init__(self, root: Path) -> None:
        paths = sorted(root.glob(f"*{_SUFFIX}"))
        if not paths:
            raise FileNotFoundError(f"no *{_SUFFIX} in {root}; set {CONTRACTS_DIR_ENV}")
        schemas = {
            path.name.removesuffix(_SUFFIX): json.loads(path.read_text(encoding="utf-8"))
            for path in paths
        }
        for schema in schemas.values():
            _Validator.check_schema(schema)
        registry: Registry[Any] = Registry().with_resources(
            (f"{BASE_URI}{name}{_SUFFIX}", DRAFT202012.create_resource(schema))
            for name, schema in schemas.items()
        )
        self._validators = {
            name: _Validator(schema, registry=registry, format_checker=_Validator.FORMAT_CHECKER)
            for name, schema in schemas.items()
        }

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._validators)

    def validate(self, name: str, instance: Any) -> None:
        """Raise ``ContractError`` with every violation of contract ``name`` (``"incident.v1"``)."""
        if name not in self._validators:
            raise KeyError(f"unknown contract {name!r}")
        try:
            violations = sorted(
                Violation(_pointer(error.absolute_path), str(error.validator))
                for error in self._validators[name].iter_errors(instance)
            )
        except RecursionError:  # only objects built in code; loads_exact caps text at depth 32
            violations = [Violation("", "depth")]
        if violations:
            raise ContractError(name, violations)

    def validate_json(self, name: str, data: bytes | str) -> Any:
        """Parse untrusted JSON with ``loads_exact``, validate it and return the parsed value.

        A document the strict parser refuses is reported as a ``"json"`` violation at the root.
        """
        try:
            instance = loads_exact(data)
        except CanonicalizationError as error:
            if name not in self._validators:
                raise KeyError(f"unknown contract {name!r}") from None
            raise ContractError(name, [Violation("", "json")]) from error
        self.validate(name, instance)
        return instance


def contracts_dir() -> Path:
    """``$MESH_CONTRACTS_DIR`` if set (container images), else the repository's ``contracts/``."""
    configured = os.environ.get(CONTRACTS_DIR_ENV)
    return Path(configured) if configured else Path(__file__).resolve().parents[3] / "contracts"


@cache
def default_contracts() -> Contracts:
    return Contracts(contracts_dir())


def validate(name: str, instance: Any) -> None:
    """Validate ``instance`` against contract ``name`` from the default contracts directory."""
    default_contracts().validate(name, instance)


def validate_json(name: str, data: bytes | str) -> Any:
    """Strictly parse and validate untrusted JSON against contract ``name``; return the value."""
    return default_contracts().validate_json(name, data)
