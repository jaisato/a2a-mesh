"""What an incident run produces, and the in-process reference executor.

The A2A server runs incidents on Temporal (``a2a_mesh.diagnosis.workflow``); ``InProcessRunner``
executes the same compiled LangGraph graph in one process. It is the reference the workflow is
tested against (identical trajectories for every scenario) and what the graph tests drive.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from a2a_mesh.diagnosis.graph import (
    AGENT_NAME,
    GraphDeps,
    IncidentState,
    build_graph,
    initial_state,
)

__all__ = ["InProcessRunner", "IncidentResult", "own_usage", "work_artifacts"]


def own_usage(ledger: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Sum of this agent's ledger entries (delegated agents report their own)."""
    entries = [entry["usage"] for entry in ledger if entry["agent"] == AGENT_NAME]
    if not entries:
        return None
    return {
        "model": entries[0]["model"],
        "input_tokens": sum(e["input_tokens"] for e in entries),
        "output_tokens": sum(e["output_tokens"] for e in entries),
        "cost_usd": round(sum(e["cost_usd"] for e in entries), 6),
    }


def work_artifacts(
    diagnosis: dict[str, Any],
    plan: dict[str, Any],
    drafts: list[dict[str, Any]],
    proposals: list[dict[str, Any]],
) -> list[tuple[str, str, dict[str, Any]]]:
    """``(name, contract, value)`` of what a reviewer reviews: diagnosis, plan, drafts, tickets."""
    return [
        ("diagnosis", "diagnosis.v1", diagnosis),
        ("action-plan", "action-plan.v1", plan),
        *((f"notice-draft-{d['language']}", "notice-draft.v1", d) for d in drafts),
        *((f"ticket-proposal-{n}", "ticket-proposal.v1", p) for n, p in enumerate(proposals, 1)),
    ]


@dataclass(frozen=True, slots=True)
class IncidentResult:
    diagnosis: dict[str, Any]
    plan: dict[str, Any]
    drafts: list[dict[str, Any]]
    report: dict[str, Any]
    usage: dict[str, Any] | None  # this agent's own LLM consumption, as usage.v1
    # The review path of PR 7 (empty, and incident-report.v1, otherwise).
    proposals: list[dict[str, Any]] = field(default_factory=list)
    published: list[dict[str, Any]] = field(default_factory=list)
    tickets: list[dict[str, Any]] = field(default_factory=list)
    report_contract: str = "incident-report.v1"

    @classmethod
    def from_state(cls, state: IncidentState) -> "IncidentResult":
        return cls(
            diagnosis=state["diagnosis"],
            plan=state["plan"],
            drafts=state.get("drafts", []),
            report=state["report"],
            usage=own_usage(state["usage"]),
            proposals=state.get("proposals", []),
            published=state.get("published", []),
            tickets=state.get("tickets", []),
            report_contract=state.get("report_contract", "incident-report.v1"),
        )

    def artifacts(self) -> list[tuple[str, str, dict[str, Any]]]:
        """``(name, contract, value)`` per artifact: diagnosis, plan, drafts, proposals, what the
        review published and opened, and the report."""
        return [
            *work_artifacts(self.diagnosis, self.plan, self.drafts, self.proposals),
            *(
                (f"published-notice-{p['language']}", "published-notice.v1", p)
                for p in self.published
            ),
            *((f"ticket-ref-{n}", "ticket-ref.v1", t) for n, t in enumerate(self.tickets, 1)),
            ("incident-report", self.report_contract, self.report),
        ]


class InProcessRunner:
    def __init__(self, deps: GraphDeps) -> None:
        self._deps = deps
        self._graph = build_graph(deps)

    async def run(self, request: Mapping[str, Any]) -> tuple[IncidentState, list[str]]:
        """The final state and the nodes in the order they finished."""
        state: IncidentState = initial_state(request, self._deps.policy)
        finished: list[str] = []
        async for mode, chunk in self._graph.astream(state, stream_mode=["updates", "values"]):
            if mode == "updates":
                finished += list(chunk)
            else:
                state = cast("IncidentState", chunk)
        return state, finished
