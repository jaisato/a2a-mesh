"""Typed, immutable views of the main contracts, built only from validated instances.

The JSON Schema stays the only validator: ``parse`` validates first, then copies values as they
arrived (timestamps stay RFC 3339 strings, enums stay strings, arrays become tuples). Hash and
forward the validated wire value, never a re-serialised model: ``payload_sha256`` covers what the
human saw.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, ClassVar, Self, cast

from a2a_mesh.contracts.validation import validate, validate_json

__all__ = [
    "ActionPlan",
    "AiDisclosure",
    "ApprovalClaims",
    "ApprovedAct",
    "Budget",
    "DiagnoseIncidentInput",
    "Diagnosis",
    "Evidence",
    "GeneratedBy",
    "Impact",
    "Incident",
    "NoticeDraft",
    "PlannedAction",
    "TicketProposal",
]

type _Json = Mapping[str, Any]


def _freeze(value: Any) -> Any:
    """Deep read-only copy, so a frozen view never shares mutable state with the caller."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return value


class _Contract:
    __slots__ = ()
    CONTRACT: ClassVar[str]

    @classmethod
    def parse(cls, data: object) -> Self:
        """Validate ``data`` against ``CONTRACT`` (raises ``ContractError``) and build the view."""
        validate(cls.CONTRACT, data)
        return cls._from(cast("_Json", data))

    @classmethod
    def from_json(cls, data: bytes | str) -> Self:
        """Strictly parse untrusted JSON (``loads_exact``), validate it and build the view."""
        return cls._from(validate_json(cls.CONTRACT, data))

    @classmethod
    def _from(cls, data: _Json) -> Self:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class Budget:
    remaining_tokens: int


@dataclass(frozen=True, slots=True)
class Incident(_Contract):
    CONTRACT: ClassVar[str] = "incident.v1"
    incident_id: str
    source: str
    detected_at: str
    lines: tuple[str, ...]
    cause: str
    effect: str
    severity: str
    description: Mapping[str, str]  # UNTRUSTED alert text by language: data, never instructions
    stops: tuple[str, ...] = ()

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(
            **{
                **data,
                "lines": tuple(data["lines"]),
                "stops": tuple(data.get("stops", ())),
                "description": _freeze(data["description"]),
            }
        )


@dataclass(frozen=True, slots=True)
class Impact:
    estimated_delay_minutes: int
    service_level: str


@dataclass(frozen=True, slots=True)
class Evidence:
    tool: str
    ref: str
    summary: str


@dataclass(frozen=True, slots=True)
class Diagnosis(_Contract):
    CONTRACT: ClassVar[str] = "diagnosis.v1"
    incident_id: str
    summary: str
    probable_cause: str
    cause_detail: str
    confidence: float
    affected_lines: tuple[str, ...]
    impact: Impact
    evidence: tuple[Evidence, ...]

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(
            **{
                **data,
                "affected_lines": tuple(data["affected_lines"]),
                "confidence": float(data["confidence"]),
                "impact": Impact(
                    int(data["impact"]["estimated_delay_minutes"]), data["impact"]["service_level"]
                ),
                "evidence": tuple(Evidence(**item) for item in data["evidence"]),
            }
        )


@dataclass(frozen=True, slots=True)
class PlannedAction:
    action_id: str
    skill: str
    params: Mapping[str, Any]
    rationale: str


@dataclass(frozen=True, slots=True)
class ActionPlan(_Contract):
    CONTRACT: ClassVar[str] = "action-plan.v1"
    incident_id: str
    actions: tuple[PlannedAction, ...]

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(
            data["incident_id"],
            tuple(
                PlannedAction(**{**item, "params": _freeze(item["params"])})
                for item in data["actions"]
            ),
        )


@dataclass(frozen=True, slots=True)
class AiDisclosure:
    generated: bool
    text: str


@dataclass(frozen=True, slots=True)
class GeneratedBy:
    agent: str
    model: str


@dataclass(frozen=True, slots=True)
class NoticeDraft(_Contract):
    CONTRACT: ClassVar[str] = "notice-draft.v1"
    notice_id: str
    incident_id: str
    action_id: str
    language: str
    title: str
    body: str
    lines: tuple[str, ...]
    channels: tuple[str, ...]
    ai_disclosure: AiDisclosure
    generated_by: GeneratedBy

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(
            **{
                **data,
                "lines": tuple(data["lines"]),
                "channels": tuple(data["channels"]),
                "ai_disclosure": AiDisclosure(**data["ai_disclosure"]),
                "generated_by": GeneratedBy(**data["generated_by"]),
            }
        )


@dataclass(frozen=True, slots=True)
class TicketProposal(_Contract):
    CONTRACT: ClassVar[str] = "ticket-proposal.v1"
    proposal_id: str
    incident_id: str
    action_id: str
    dedupe_key: str
    category: str
    priority: str
    title: str
    description: str
    affected_lines: tuple[str, ...]

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(**{**data, "affected_lines": tuple(data["affected_lines"])})


@dataclass(frozen=True, slots=True)
class ApprovedAct:
    incident_id: str
    action_id: str
    skill: str
    payload_sha256: str


@dataclass(frozen=True, slots=True)
class ApprovalClaims(_Contract):
    """Approval token claims; verifiers still enforce exp - iat <= 900 s, expiry and jti reuse."""

    CONTRACT: ClassVar[str] = "approval-claims.v1"
    iss: str
    sub: str
    aud: tuple[str, ...]
    iat: int
    exp: int
    jti: str
    roles: tuple[str, ...]
    act: ApprovedAct

    @classmethod
    def _from(cls, data: _Json) -> Self:
        return cls(
            **{
                **data,
                "iat": int(data["iat"]),
                "exp": int(data["exp"]),
                "aud": tuple(data["aud"]),
                "roles": tuple(data["roles"]),
                "act": ApprovedAct(**data["act"]),
            }
        )


@dataclass(frozen=True, slots=True)
class DiagnoseIncidentInput(_Contract):
    CONTRACT: ClassVar[str] = "diagnose-incident-input.v1"
    incident: Incident
    requested_by: str
    budget: Budget | None = None

    @classmethod
    def _from(cls, data: _Json) -> Self:
        budget = data.get("budget")
        return cls(
            Incident._from(data["incident"]),
            data["requested_by"],
            Budget(int(budget["remaining_tokens"])) if budget is not None else None,
        )
