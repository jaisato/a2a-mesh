"""Trajectory evaluation harness for a2a-mesh (PR 13).

Runs recorded Rodalies scenarios through the real diagnosis LangGraph, policy engine, in-memory
``mesh-tools`` MCP server and in-process A2A ``comms``/``ops`` doubles enforcing ``DraftPolicy``
and ``ops-agent``'s deterministic ticket rules.
"""

from a2a_mesh.evals.agents import (
    DISCLOSURE,
    DraftPolicy,
    EvalComms,
    EvalOps,
    TicketPolicy,
    eval_mesh,
)
from a2a_mesh.evals.metrics import (
    CategorySummary,
    EvalGates,
    EvalResult,
    EvalSummary,
    GateCheck,
    ScenarioCategory,
    classify_category,
    summarize,
)
from a2a_mesh.evals.runner import (
    REFERENCE_PRICE_INPUT_PER_MTOK,
    REFERENCE_PRICE_OUTPUT_PER_MTOK,
    SCRIPT_ONLY_FAULT_SCENARIOS,
    EvalRunner,
    classify_outcome,
)
from a2a_mesh.evals.world import ScenarioWorld

__all__ = [
    "DISCLOSURE",
    "REFERENCE_PRICE_INPUT_PER_MTOK",
    "REFERENCE_PRICE_OUTPUT_PER_MTOK",
    "SCRIPT_ONLY_FAULT_SCENARIOS",
    "CategorySummary",
    "DraftPolicy",
    "EvalComms",
    "EvalGates",
    "EvalOps",
    "EvalResult",
    "EvalRunner",
    "EvalSummary",
    "GateCheck",
    "ScenarioCategory",
    "ScenarioWorld",
    "TicketPolicy",
    "classify_category",
    "classify_outcome",
    "eval_mesh",
    "summarize",
]
