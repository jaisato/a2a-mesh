"""How the A2A server runs an incident: behind ``IncidentRunner``, so PR 6 can swap in Temporal.

``InProcessRunner`` executes the compiled graph in the server process and reports each finished
node; the Temporal runner will start ``IncidentResponseWorkflow`` (id ``incident-<id>``) instead
and follow it, with the same inputs and results.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

from a2a_mesh.diagnosis.graph import (
    AGENT_NAME,
    GraphDeps,
    IncidentState,
    build_graph,
    initial_state,
)

__all__ = ["InProcessRunner", "IncidentResult", "IncidentRunner", "StepCallback", "own_usage"]

type StepCallback = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class IncidentResult:
    diagnosis: dict[str, Any]
    plan: dict[str, Any]
    drafts: list[dict[str, Any]]
    report: dict[str, Any]
    usage: dict[str, Any] | None  # this agent's own LLM consumption, as usage.v1


class IncidentRunner(Protocol):
    async def run(self, request: Mapping[str, Any], on_step: StepCallback) -> IncidentResult: ...


def own_usage(ledger: Sequence[Mapping[str, Any]], model: str) -> dict[str, Any] | None:
    """Sum of this agent's ledger entries (delegated agents report their own)."""
    entries = [entry["usage"] for entry in ledger if entry["agent"] == AGENT_NAME]
    if not entries:
        return None
    return {
        "model": model,
        "input_tokens": sum(e["input_tokens"] for e in entries),
        "output_tokens": sum(e["output_tokens"] for e in entries),
        "cost_usd": round(sum(e["cost_usd"] for e in entries), 6),
    }


class InProcessRunner:
    def __init__(self, deps: GraphDeps) -> None:
        self._deps = deps
        self._graph = build_graph(deps)

    async def run(self, request: Mapping[str, Any], on_step: StepCallback) -> IncidentResult:
        state: IncidentState = initial_state(request, self._deps.policy)
        async for mode, chunk in self._graph.astream(state, stream_mode=["updates", "values"]):
            if mode == "updates":
                for node in chunk:
                    await on_step(node)
            else:
                state = cast("IncidentState", chunk)
        return IncidentResult(
            diagnosis=state["diagnosis"],
            plan=state["plan"],
            drafts=state.get("drafts", []),
            report=state["report"],
            usage=own_usage(state["usage"], self._deps.llm.model),
        )
