"""The mesh's OpenTelemetry instruments (OTLP to the collector; docs/observability.md).

Attributes are fixed codes from ``redaction.METRIC_KEYS`` (a View drops any other key), never
identifiers with unbounded cardinality such as incident or task ids. Token usage follows the GenAI
convention (``gen_ai.client.token.usage``); everything else is ``mesh.*``.
"""

from typing import Final

from opentelemetry import metrics

__all__ = [
    "A2A_ERRORS",
    "ESCALATIONS",
    "INCIDENTS_COMPLETED",
    "INCIDENTS_STARTED",
    "LLM_COST",
    "RELAY_REFUSED",
    "REVIEW_WAIT",
    "SIDE_EFFECTS",
    "TOKEN_USAGE",
]

_METER: Final = metrics.get_meter("a2a_mesh")

INCIDENTS_STARTED: Final = _METER.create_counter(
    "mesh.incidents.started", unit="{incident}", description="Incident runs started."
)
INCIDENTS_COMPLETED: Final = _METER.create_counter(
    "mesh.incidents.completed",
    unit="{incident}",
    description="Incident runs that ended, by mesh.outcome.",
)
REVIEW_WAIT: Final = _METER.create_histogram(
    "mesh.review.wait",
    unit="s",
    description="Time from review request to the human decision (or expiry), by mesh.outcome.",
)
ESCALATIONS: Final = _METER.create_counter(
    "mesh.escalations", unit="{escalation}", description="Review escalations, by mesh.stage."
)
SIDE_EFFECTS: Final = _METER.create_counter(
    "mesh.side_effects",
    unit="{effect}",
    description="Approved side effects attempted, by mesh.skill and mesh.result.",
)
TOKEN_USAGE: Final = _METER.create_histogram(
    "gen_ai.client.token.usage",
    unit="{token}",
    description="Tokens per model call, by gen_ai.token.type, model and observatory.feature.",
)
LLM_COST: Final = _METER.create_counter(
    "mesh.llm.cost", unit="USD", description="Model cost, by model and observatory.feature."
)
A2A_ERRORS: Final = _METER.create_counter(
    "mesh.a2a.errors",
    unit="{error}",
    description="A2A calls that failed, client or server side, by a2a.method.name and error.type.",
)
RELAY_REFUSED: Final = _METER.create_counter(
    "mesh.relay.refused",
    unit="{connection}",
    description="Connections the siblings relay refused, by mesh.reason.",
)
