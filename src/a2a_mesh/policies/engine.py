"""Load ``policies/policies.yaml`` and apply it to LLM-proposed plans, failing closed.

Adapted from agentmesh ``src/agentmesh/guardrails/policy_engine.py`` (its ADR-0003: "the model
proposes, the policy disposes"): the policy is data evaluated outside the LLM, anything it does not
list is denied, and a malformed file stops the process instead of degrading to "allow". Here the
file's shape is checked with a JSON Schema (the same validator the contracts use) plus the rules
a schema cannot say: a skill with side effects is never requestable and always requires an approval,
and the review timers of each severity strictly increase. ``authorize_delegation`` is the code-side
gate: a side effect is never delegated without an approval token, whatever the file says.
"""

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

import yaml
from jsonschema import Draft202012Validator

__all__ = [
    "LANGUAGE_ORDER",
    "POLICY_FILE_ENV",
    "SEVERITIES",
    "ApprovalRequired",
    "Drop",
    "PolicyEngine",
    "PolicyError",
    "default_policy_path",
    "load_policy",
]

POLICY_FILE_ENV: Final = "MESH_POLICY_FILE"
TASK_TOKEN_BUDGET_ENV: Final = "MESH_TASK_TOKEN_BUDGET"  # noqa: S105 - a variable name
LANGUAGE_ORDER: Final = ("ca", "es", "en")
SEVERITIES: Final = ("UNKNOWN_SEVERITY", "INFO", "WARNING", "SEVERE")  # incident.v1 severity
_MAX_REVIEW_MINUTES: Final = 7 * 24 * 60
_MAX_TOKENS: Final = 10_000_000  # usage.v1 tokens bound
_SKILL_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")

_SKILL = {
    "type": "object",
    "additionalProperties": False,
    "required": ["side_effect", "requestable"],
    "properties": {
        "side_effect": {"type": "boolean"},
        "requestable": {"type": "boolean"},
        "max_per_incident": {"type": "integer", "minimum": 1, "maximum": 5},
        "requires_approval": {"type": "boolean"},
    },
}
_MINUTES = {"type": "integer", "minimum": 1, "maximum": _MAX_REVIEW_MINUTES}
_TIMERS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["remind_after", "escalate_after", "expire_after"],
    "properties": {"remind_after": _MINUTES, "escalate_after": _MINUTES, "expire_after": _MINUTES},
}
_LANGUAGES = {
    "type": "array",
    "minItems": 1,
    "uniqueItems": True,
    "items": {"enum": list(LANGUAGE_ORDER)},
}
_SCHEMA: Final = {
    "type": "object",
    "additionalProperties": False,
    "required": ["version", "limits", "skills", "languages", "notices", "budget", "review"],
    "properties": {
        "version": {"const": 1},
        "limits": {
            "type": "object",
            "additionalProperties": False,
            "required": ["max_actions_per_incident"],
            "properties": {
                "max_actions_per_incident": {"type": "integer", "minimum": 0, "maximum": 5}
            },
        },
        "skills": {
            "type": "object",
            "minProperties": 1,
            "propertyNames": {"pattern": "^[a-z][a-z_]{0,63}$"},
            "additionalProperties": _SKILL,
        },
        "languages": {
            "type": "object",
            "additionalProperties": False,
            "required": ["default"],
            "properties": {
                "default": _LANGUAGES,
                "lines": {
                    "type": "object",
                    "propertyNames": {"pattern": "^[A-Za-z0-9_-]{1,16}$"},
                    "additionalProperties": _LANGUAGES,
                },
            },
        },
        "notices": {
            "type": "object",
            "additionalProperties": False,
            "required": ["channels"],
            "properties": {
                "channels": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"enum": ["web", "app", "station_display"]},
                }
            },
        },
        "budget": {
            "type": "object",
            "additionalProperties": False,
            "required": ["task_tokens", "llm_call_floor_tokens"],
            "properties": {
                "task_tokens": {"type": "integer", "minimum": 1, "maximum": _MAX_TOKENS},
                "llm_call_floor_tokens": {"type": "integer", "minimum": 0, "maximum": _MAX_TOKENS},
            },
        },
        "review": {
            "type": "object",
            "additionalProperties": False,
            "required": ["escalation", "min_approval_seconds"],
            "properties": {
                "min_approval_seconds": {"type": "integer", "minimum": 0, "maximum": 840},
                "escalation": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": list(SEVERITIES),
                    "properties": dict.fromkeys(SEVERITIES, _TIMERS),
                },
            },
        },
    },
}
_VALIDATOR: Final = Draft202012Validator(_SCHEMA)


class PolicyError(ValueError):
    """The policy file is missing, unreadable or malformed: the caller must not start."""


class ApprovalRequired(PolicyError):  # noqa: N818 - a refusal, named after what is missing
    """A side effect was about to be delegated without a human approval token."""


@dataclass(frozen=True, slots=True)
class Drop:
    """A planned action the policy removed, and why (``skill`` is ``"unknown"`` if unprintable)."""

    skill: str
    reason: str  # "skill_not_allowed" | "skill_limit" | "max_actions" | "malformed"


@dataclass(frozen=True, slots=True)
class _Skill:
    side_effect: bool
    requestable: bool
    max_per_incident: int
    requires_approval: bool


def _printable_skill(value: object) -> str:
    # The value comes from LLM output: keep it only when it is a short lowercase identifier.
    if isinstance(value, str) and _SKILL_NAME.fullmatch(value):
        return value
    return "unknown"


class PolicyEngine:
    """The parsed policy. Built only by ``load_policy``/``from_mapping``, so it is always valid."""

    def __init__(self, document: Mapping[str, Any]) -> None:
        self._max_actions: int = document["limits"]["max_actions_per_incident"]
        self._skills = {
            name: _Skill(
                spec["side_effect"],
                spec["requestable"],
                spec.get("max_per_incident", 5),
                spec.get("requires_approval", False),
            )
            for name, spec in document["skills"].items()
        }
        self.min_approval_seconds: int = document["review"]["min_approval_seconds"]
        self._review_timers: dict[str, tuple[int, int, int]] = {
            severity: (
                timers["remind_after"] * 60,
                timers["escalate_after"] * 60,
                timers["expire_after"] * 60,
            )
            for severity, timers in document["review"]["escalation"].items()
        }
        self._default_languages: tuple[str, ...] = tuple(document["languages"]["default"])
        self._line_languages: dict[str, tuple[str, ...]] = {
            line: tuple(languages)
            for line, languages in document["languages"].get("lines", {}).items()
        }
        self.channels: tuple[str, ...] = tuple(document["notices"]["channels"])
        self.task_tokens: int = document["budget"]["task_tokens"]
        self.llm_call_floor_tokens: int = document["budget"]["llm_call_floor_tokens"]

    @classmethod
    def from_mapping(cls, document: object) -> "PolicyEngine":
        errors = sorted(_VALIDATOR.iter_errors(document), key=lambda error: list(error.path))
        if errors:
            where = "/".join(str(token) for token in errors[0].absolute_path) or "/"
            raise PolicyError(f"malformed policy at {where}: {errors[0].validator}")
        valid = cast("Mapping[str, Any]", document)  # the schema guarantees the shape
        for name, spec in valid["skills"].items():
            if spec["requestable"] and spec["side_effect"]:
                raise PolicyError(f"skill {name!r} has side effects and cannot be requestable")
            if spec["side_effect"] and not spec.get("requires_approval", False):
                raise PolicyError(f"skill {name!r} has side effects and must require an approval")
        for severity, timers in valid["review"]["escalation"].items():
            if not timers["remind_after"] < timers["escalate_after"] < timers["expire_after"]:
                raise PolicyError(f"review timers of {severity} must strictly increase")
        return cls(valid)

    @property
    def max_actions(self) -> int:
        return self._max_actions

    def is_requestable(self, skill: str) -> bool:
        """Whether a plan may contain ``skill``; unknown skills are denied."""
        spec = self._skills.get(skill)
        return spec is not None and spec.requestable and not spec.side_effect

    def has_side_effect(self, skill: str) -> bool:
        """Fail closed: an unknown skill is treated as having side effects."""
        spec = self._skills.get(skill)
        return spec is None or spec.side_effect

    def requires_approval(self, skill: str) -> bool:
        """Fail closed: an unknown skill, like any side effect, needs a human approval."""
        spec = self._skills.get(skill)
        return spec is None or spec.side_effect or spec.requires_approval

    def authorize_delegation(self, skill: str, approval: str | None) -> None:
        """Refuse to delegate ``skill`` when it needs an approval and none comes with it.

        Every delegation goes through here, so no configuration and no caller can send a side
        effect without the token; the receiving agent then verifies the token itself.
        """
        if self.requires_approval(skill) and not approval:
            raise ApprovalRequired(f"{skill} needs a human approval token and has none")

    def review_timers(self, severity: str) -> tuple[int, int, int]:
        """Seconds after a review opens to remind, to escalate and to cancel what is undecided."""
        return self._review_timers[severity]

    def languages_for(self, lines: Iterable[str]) -> tuple[str, ...]:
        """Mandatory notice languages: the union over the incident's lines, in a fixed order."""
        wanted: set[str] = set()
        for line in lines:
            wanted.update(self._line_languages.get(line, self._default_languages))
        return tuple(language for language in LANGUAGE_ORDER if language in wanted)

    def task_budget(self, requested: int | None = None) -> int:
        """Tokens for one task: the policy or ``MESH_TASK_TOKEN_BUDGET``, capped by the caller."""
        configured = os.environ.get(TASK_TOKEN_BUDGET_ENV)
        budget = self.task_tokens
        if configured is not None:
            if not configured.isdigit() or not 0 < int(configured) <= _MAX_TOKENS:
                raise PolicyError(f"{TASK_TOKEN_BUDGET_ENV} must be an integer in 1..{_MAX_TOKENS}")
            budget = int(configured)
        return budget if requested is None else min(budget, requested)

    def filter_actions(
        self, actions: Sequence[object]
    ) -> tuple[list[Mapping[str, Any]], list[Drop]]:
        """Keep the actions the policy allows, in order; the caller still validates the result.

        Dropped: entries that are not objects, skills that are unknown or not requestable (side
        effects included), a skill beyond its ``max_per_incident`` and anything past the action cap.
        """
        kept: list[Mapping[str, Any]] = []
        drops: list[Drop] = []
        per_skill: dict[str, int] = {}
        for action in actions:
            if not isinstance(action, Mapping):
                drops.append(Drop("unknown", "malformed"))
                continue
            skill = _printable_skill(action.get("skill"))
            if not self.is_requestable(skill):
                drops.append(Drop(skill, "skill_not_allowed"))
            elif per_skill.get(skill, 0) >= self._skills[skill].max_per_incident:
                drops.append(Drop(skill, "skill_limit"))
            elif len(kept) >= self._max_actions:
                drops.append(Drop(skill, "max_actions"))
            else:
                per_skill[skill] = per_skill.get(skill, 0) + 1
                kept.append(action)
        return kept, drops


def default_policy_path() -> Path:
    """``$MESH_POLICY_FILE`` if set (container images), else the repository's policy file."""
    configured = os.environ.get(POLICY_FILE_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "policies" / "policies.yaml"


def load_policy(path: Path | None = None) -> PolicyEngine:
    """Read and check the policy; any problem raises ``PolicyError`` (fail closed)."""
    source = path or default_policy_path()
    try:
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise PolicyError(f"cannot read policy {source.name}: {type(error).__name__}") from error
    return PolicyEngine.from_mapping(document)
