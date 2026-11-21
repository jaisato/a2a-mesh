"""The incident graph: gather_context -> diagnose -> plan_actions -> delegate_drafts -> report.

Built for durable execution (PR 6, ADR-0005): ``IncidentResponseWorkflow`` walks this topology with
each node as a Temporal activity and the same routing function, and ``delegate_all`` is shared by
both executors. The state is plain JSON, nodes are idempotent functions of their input state
(their only side effects are read-only tool calls, LLM calls and an idempotent delegation keyed by
``action_id``), the routing function is pure, every message carries an explicit id, nothing relies
on a checkpointer and nothing calls ``interrupt()``.

Context gathering is deterministic first (``get_line_status`` and ``get_active_incidents`` for the
incident's lines, always) and agentic within a bound (at most four extra read-only calls the LLM
asks for). Every LLM answer is JSON validated against its contract, with one repair retry and a
deterministic low-confidence fallback; the plan is then filtered by the policy engine. A per-task
token budget is kept in an append-only ledger: LLM steps are skipped with their fallback when less
than the policy floor remains, and the remainder is passed on to the comms agent.
"""

import hashlib
import operator
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, Protocol, TypedDict, cast

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from opentelemetry import trace

from a2a_mesh.adapters.a2a_client import (
    A2AClient,
    AgentRejected,
    AgentUnavailable,
    Delegation,
    InvalidAgentOutput,
)
from a2a_mesh.adapters.llm import LlmSettings, is_estimated, usage_record
from a2a_mesh.adapters.mcp_client import McpSession, McpToolbox, ToolOutcome, compact
from a2a_mesh.contracts import (
    CanonicalizationError,
    ContractError,
    loads_exact,
    validate,
)
from a2a_mesh.diagnosis import prompts
from a2a_mesh.policies import PolicyEngine, scan, wrap_untrusted
from a2a_mesh.registry import AgentEndpoint, AgentRegistry, UntrustedAgentError
from a2a_mesh.telemetry.metrics import INCIDENTS_COMPLETED
from a2a_mesh.telemetry.redaction import safe_value
from a2a_mesh.telemetry.spans import chat, current_trace_id, fail, record_usage

__all__ = [
    "AGENT_NAME",
    "MAX_EXTRA_TOOL_CALLS",
    "DelegateOne",
    "GraphDeps",
    "IncidentState",
    "Node",
    "action_id",
    "build_graph",
    "call_agent",
    "delegate_all",
    "delegate_notice",
    "delegate_proposal",
    "initial_state",
    "nodes",
    "remaining_tokens",
    "route_after_plan",
]

AGENT_NAME: Final = "diagnosis-agent"
MAX_EXTRA_TOOL_CALLS: Final = 4
DETERMINISTIC_TOOLS: Final = ("get_line_status", "get_active_incidents")
FALLBACK_CONFIDENCE: Final = 0.2
_SERVICE_LEVEL: Final = {"normal": "normal", "degraded": "degraded", "disrupted": "interrupted"}
_SKILL_SUFFIX: Final = {"draft_notice": "notice", "propose_ticket": "ticket"}
_ID_HASH_CHARS: Final = 12
_PENDING_AGENT: Final = {"propose_ticket": "ops-agent"}  # ops-agent arrives in PR 8


class IncidentState(TypedDict, total=False):
    """JSON-only state; list fields with ``operator.add`` are append-only across nodes."""

    request: dict[str, Any]  # validated diagnose-incident-input.v1 wire value
    budget_limit: int
    input_flags: list[str]
    tool_results: list[dict[str, Any]]
    diagnosis: dict[str, Any]
    diagnosis_source: str
    plan: dict[str, Any]
    plan_source: str
    policy_drops: list[dict[str, str]]
    actions: list[dict[str, Any]]
    drafts: list[dict[str, Any]]
    # The human-review path of the workflow (PR 7, ADR-0007); absent in the in-process graph.
    proposals: list[dict[str, Any]]  # ticket-proposal.v1 from ops-agent
    review: dict[str, Any]  # the review as incident-report.v2 records it
    published: list[dict[str, Any]]  # published-notice.v1 from comms-agent
    tickets: list[dict[str, Any]]  # ticket-ref.v1 from ops-agent
    report_contract: str  # incident-report.v1 (default) or incident-report.v2
    report: dict[str, Any]
    steps: Annotated[list[str], operator.add]
    usage: Annotated[list[dict[str, Any]], operator.add]
    llm_calls: Annotated[int, operator.add]


@dataclass(frozen=True, slots=True)
class GraphDeps:
    model: BaseChatModel
    llm: LlmSettings
    tools: McpToolbox
    registry: AgentRegistry
    a2a: A2AClient
    policy: PolicyEngine


def initial_state(request: Mapping[str, Any], policy: PolicyEngine) -> IncidentState:
    """The graph input for a validated ``diagnose-incident-input.v1`` request."""
    budget = request.get("budget")
    requested = int(budget["remaining_tokens"]) if budget is not None else None
    return {
        "request": dict(request),
        "budget_limit": policy.task_budget(requested),
        "steps": [],
        "usage": [],
        "llm_calls": 0,
    }


def used_tokens(ledger: Iterable[Mapping[str, Any]]) -> int:
    return sum(entry["usage"]["input_tokens"] + entry["usage"]["output_tokens"] for entry in ledger)


def remaining_tokens(state: IncidentState, extra: Iterable[Mapping[str, Any]] = ()) -> int:
    return max(state["budget_limit"] - used_tokens([*state.get("usage", []), *extra]), 0)


def route_after_plan(state: IncidentState) -> Literal["delegate_drafts", "report"]:
    """Pure and deterministic, as Temporal requires of code that runs in the workflow."""
    return "delegate_drafts" if state["plan"]["actions"] else "report"


def _incident(state: IncidentState) -> dict[str, Any]:
    incident: dict[str, Any] = state["request"]["incident"]
    return incident


def _incident_block(incident: Mapping[str, Any]) -> str:
    facts = {key: incident[key] for key in ("incident_id", "lines", "cause", "effect", "severity")}
    blocks = [f"Incident facts: {compact(facts)}"]
    for language, text in sorted(incident["description"].items()):
        blocks.append(wrap_untrusted(text, f"incident.description.{language}"))
    return "\n".join(blocks)


def _evidence_block(results: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(
        wrap_untrusted(compact({"ok": r["ok"], "data": r["data"]}), f"mesh-tools.{r['tool']}")
        for r in results
    )


def action_id(incident_id: str, skill: str, position: int) -> str:
    """``act-<sha256(incident_id)[:12]>-<skill>-<position>``: chosen by the graph, never the LLM.

    Injective in practice: the hash keeps case and punctuation (``AVISO_1`` and ``aviso-1``
    differ) and long ids sharing a prefix differ; the position separates actions of one plan.
    Deterministic, so a replayed node produces the same ids and delegations stay idempotent.
    """
    digest = hashlib.sha256(incident_id.encode("utf-8")).hexdigest()[:_ID_HASH_CHARS]
    return f"act-{digest}-{_SKILL_SUFFIX[skill]}-{position}"


def _violations(error: ContractError) -> str:
    return ", ".join(f"{v.pointer or '/'} ({v.keyword})" for v in error.violations[:10])


class _Llm:
    """Budgeted LLM calls for one node; every answer is metered into the ledger."""

    def __init__(self, deps: GraphDeps, state: IncidentState, node: str) -> None:
        self._deps = deps
        self._state = state
        self._node = node
        self.usage: list[dict[str, Any]] = []
        self.calls = 0

    def affordable(self) -> bool:
        return remaining_tokens(self._state, self.usage) >= self._deps.policy.llm_call_floor_tokens

    async def ask(
        self, messages: list[BaseMessage], tools: list[dict[str, Any]] | None = None
    ) -> AIMessage | None:
        if not self.affordable():
            return None
        model: Any = self._deps.model.bind_tools(tools) if tools else self._deps.model
        if not tools:
            model = model.bind(response_format={"type": "json_object"})
        self.calls += 1
        metadata = {"incident_id": _incident(self._state)["incident_id"], "mesh_node": self._node}
        settings = self._deps.llm
        with chat(settings.model, self._node, settings.provider) as span:
            try:
                answer = await model.ainvoke(messages, config={"metadata": metadata})
            except Exception as error:  # noqa: BLE001 - any LLM failure degrades to the fallback
                fail(span, type(error).__name__)
                return None
            if not isinstance(answer, AIMessage):
                fail(span, "invalid_answer")
                return None
            usage = usage_record(answer, settings, messages)
            record_usage(
                span,
                request_model=safe_value(settings.model),
                response_model=safe_value(
                    str(answer.response_metadata.get("model_name") or settings.model)
                ),
                feature=self._node,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                cost_usd=usage["cost_usd"],
            )
        entry = {"step": self._node, "agent": AGENT_NAME, "usage": usage}
        self.usage.append({**entry, "estimated": True} if is_estimated(answer) else entry)
        return answer


def _parse_object(answer: AIMessage | None) -> dict[str, Any] | None:
    if answer is None or not isinstance(answer.content, str):
        return None
    try:
        value = loads_exact(answer.content.strip())
    except CanonicalizationError:
        return None
    return value if isinstance(value, dict) else None


async def _structured(
    llm: _Llm,
    messages: list[BaseMessage],
    contract: str,
    shape: Any,
) -> dict[str, Any] | None:
    """Ask, validate ``shape(parsed)`` against ``contract`` and repair once; None means fallback."""
    for _attempt in range(2):
        answer = await llm.ask(messages)
        parsed = _parse_object(answer)
        candidate = shape(parsed) if parsed is not None else None
        if candidate is None:
            violations = "/ (json)"
        else:
            try:
                validate(contract, candidate)
            except ContractError as error:
                violations = _violations(error)
            else:
                return cast("dict[str, Any]", candidate)
        if answer is None:
            return None
        messages = [
            *messages,
            answer,
            HumanMessage(
                prompts.REPAIR.format(contract=contract, violations=violations),
                id=f"repair-{contract}",
            ),
        ]
    return None


class Node(Protocol):
    def __call__(self, state: IncidentState) -> Awaitable[IncidentState]: ...


# One draft_notice delegation, given the delegation usage so far: {"action", "drafts", "usage"}.
type DelegateOne = Callable[[dict[str, Any], list[dict[str, Any]]], Awaitable[dict[str, Any]]]


def nodes(deps: GraphDeps) -> dict[str, Node]:
    """The graph's LLM and tool nodes; the Temporal workflow runs each one as an activity."""

    async def deterministic_calls(session: McpSession, lines: list[str]) -> list[dict[str, Any]]:
        results = []
        for tool, args in (
            ("get_line_status", {"line_ids": lines}),
            ("get_active_incidents", {"line_ids": lines}),
        ):
            outcome = await session.call(tool, args)
            results.append(_result(tool, "deterministic", args, outcome))
        return results

    async def gather_context(state: IncidentState) -> IncidentState:
        incident = _incident(state)
        lines = incident["lines"]
        llm = _Llm(deps, state, "gather_context")
        results: list[dict[str, Any]] = []
        try:
            async with deps.tools.session() as session:
                results = await deterministic_calls(session, lines)
                offered = [
                    spec
                    for spec in await session.read_only_tools()
                    if spec.name not in DETERMINISTIC_TOOLS
                ]
                results += await _agentic_calls(llm, session, incident, results, offered)
        except Exception:  # noqa: BLE001 - mesh-tools down: diagnose from the incident alone
            results = results or [
                _result(
                    tool,
                    "deterministic",
                    {"line_ids": lines},
                    ToolOutcome(False, {"error": "mesh-tools unavailable"}),
                )
                for tool in DETERMINISTIC_TOOLS
            ]
        return {
            "input_flags": list(scan(incident["description"].values())),
            "tool_results": results,
            "steps": ["gather_context"],
            "usage": llm.usage,
            "llm_calls": llm.calls,
        }

    async def diagnose(state: IncidentState) -> IncidentState:
        incident = _incident(state)
        llm = _Llm(deps, state, "diagnose")
        messages: list[BaseMessage] = [
            SystemMessage(prompts.DIAGNOSE, id="sys-diagnose"),
            HumanMessage(
                f"{_incident_block(incident)}\nEvidence:\n{_evidence_block(state['tool_results'])}",
                id="ctx-diagnose",
            ),
        ]
        diagnosis = await _structured(
            llm,
            messages,
            "diagnosis.v1",
            lambda parsed: {**parsed, "incident_id": incident["incident_id"]},
        )
        source = "llm"
        if diagnosis is None:
            diagnosis, source = _fallback_diagnosis(incident, state["tool_results"]), "fallback"
        return {
            "diagnosis": diagnosis,
            "diagnosis_source": source,
            "steps": ["diagnose"],
            "usage": llm.usage,
            "llm_calls": llm.calls,
        }

    async def plan_actions(state: IncidentState) -> IncidentState:
        incident = _incident(state)
        llm = _Llm(deps, state, "plan_actions")
        requestable = [
            s for s in ("draft_notice", "propose_ticket") if deps.policy.is_requestable(s)
        ]
        messages: list[BaseMessage] = [
            SystemMessage(
                prompts.PLAN.replace("{skills}", ", ".join(requestable)).replace(
                    "{max_actions}", str(deps.policy.max_actions)
                ),
                id="sys-plan",
            ),
            HumanMessage(
                f"{_incident_block(incident)}\n"
                + wrap_untrusted(compact(state["diagnosis"]), "diagnosis (LLM output)"),
                id="ctx-plan",
            ),
        ]
        drops: list[dict[str, str]] = []

        def shape(parsed: dict[str, Any]) -> dict[str, Any] | None:
            actions = parsed.get("actions")
            if not isinstance(actions, list):
                return None
            kept, dropped = deps.policy.filter_actions(actions)
            drops[:] = [{"skill": d.skill, "reason": d.reason} for d in dropped]
            return {
                "incident_id": incident["incident_id"],
                "actions": [
                    {**action, "action_id": action_id(incident["incident_id"], action["skill"], n)}
                    for n, action in enumerate(kept, start=1)
                ],
            }

        plan = await _structured(llm, messages, "action-plan.v1", shape)
        source = "llm"
        if plan is None:
            plan, source, drops = _fallback_plan(incident, deps.policy), "fallback", []
        return {
            "plan": plan,
            "plan_source": source,
            "policy_drops": drops,
            "steps": ["plan_actions"],
            "usage": llm.usage,
            "llm_calls": llm.calls,
        }

    async def report(state: IncidentState) -> IncidentState:
        actions = state.get("actions") or [
            _action(a, _PENDING_AGENT.get(a["skill"], "comms-agent"), "pending_agent", [])
            for a in state["plan"]["actions"]
        ]
        steps = [*state["steps"], "report"]
        used = used_tokens(state["usage"])
        document = {
            "incident_id": _incident(state)["incident_id"],
            "outcome": "partial" if any(a["status"] == "failed" for a in actions) else "completed",
            "diagnosis_source": state["diagnosis_source"],
            "plan_source": state["plan_source"],
            "input_flags": state["input_flags"],
            "steps": steps,
            "llm_calls": state["llm_calls"],
            "tool_calls": [
                {"tool": r["tool"], "origin": r["origin"], "ok": r["ok"]}
                for r in state["tool_results"]
            ],
            "policy_drops": state["policy_drops"],
            "actions": actions,
            "budget": {
                "limit_tokens": state["budget_limit"],
                "used_tokens": min(used, 10_000_000),
                "remaining_tokens": remaining_tokens(state),
            },
            "usage": state["usage"],
        }
        if (trace_id := current_trace_id()) is not None:
            document["trace_id"] = trace_id  # the run's trace in Jaeger or Observatory
        validate("incident-report.v1", document)
        outcome = str(document["outcome"])
        trace.get_current_span().set_attribute("mesh.outcome", outcome)
        INCIDENTS_COMPLETED.add(1, {"mesh.outcome": outcome})
        return {"report": document, "steps": ["report"]}

    return {
        "gather_context": gather_context,
        "diagnose": diagnose,
        "plan_actions": plan_actions,
        "report": report,
    }


def build_graph(
    deps: GraphDeps,
) -> CompiledStateGraph[IncidentState, None, IncidentState, IncidentState]:
    """The compiled graph, run in process; the Temporal workflow walks the same topology."""
    node = nodes(deps)

    async def delegate_drafts(state: IncidentState) -> IncidentState:
        async def one(action: dict[str, Any], usage: list[dict[str, Any]]) -> dict[str, Any]:
            message_id = f"msg-{action['action_id']}"
            return await delegate_notice(deps, state, action, usage, message_id=message_id)

        return await delegate_all(state, one)

    graph = StateGraph(IncidentState)
    for name in ("gather_context", "diagnose", "plan_actions"):
        graph.add_node(name, node[name])
    graph.add_node("delegate_drafts", delegate_drafts)
    graph.add_node("report", node["report"])
    graph.add_edge(START, "gather_context")
    graph.add_edge("gather_context", "diagnose")
    graph.add_edge("diagnose", "plan_actions")
    graph.add_conditional_edges("plan_actions", route_after_plan, ["delegate_drafts", "report"])
    graph.add_edge("delegate_drafts", "report")
    graph.add_edge("report", END)
    return graph.compile()


async def delegate_all(
    state: IncidentState, delegate_one: DelegateOne, delegate_ticket: DelegateOne | None = None
) -> IncidentState:
    """The ``delegate_drafts`` update: no I/O of its own, so the workflow runs it as is.

    Without ``delegate_ticket`` (the in-process graph and runs started before PR 7) a
    ``propose_ticket`` action stays ``pending_agent``; with it, ops-agent proposes the ticket.

    Workflow code: this function, ``route_after_plan``, ``_action`` and ``_PENDING_AGENT`` run
    inside ``IncidentResponseWorkflow``, so changing what they decide is a workflow change that
    must keep the recorded histories replaying (``workflow.patched``, ADR-0005).
    """
    actions: list[dict[str, Any]] = []
    drafts: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    usage: list[dict[str, Any]] = []
    for action in state["plan"]["actions"]:
        if action["skill"] == "draft_notice":
            outcome = await delegate_one(action, usage)
        elif delegate_ticket is not None:
            outcome = await delegate_ticket(action, usage)
        else:
            actions.append(_action(action, _PENDING_AGENT[action["skill"]], "pending_agent", []))
            continue
        actions.append(outcome["action"])
        drafts += outcome.get("drafts", [])
        proposals += outcome.get("proposals", [])
        usage += outcome["usage"]
    update: IncidentState = {
        "actions": actions,
        "drafts": drafts,
        "steps": ["delegate_drafts"],
        "usage": usage,
    }
    if delegate_ticket is not None:
        update["proposals"] = proposals
    return update


async def call_agent(
    deps: GraphDeps,
    skill: str,
    request: Mapping[str, Any],
    *,
    input_contract: str,
    output_contract: str,
    message_id: str,
    task_id: str | None = None,
    on_task: Callable[[str], Awaitable[None]] | None = None,
    approval: str | None = None,
) -> tuple[AgentEndpoint, Delegation]:
    """Every delegation of the mesh: the policy gate first, so no side effect leaves unapproved."""
    deps.policy.authorize_delegation(skill, approval)
    endpoint = await deps.registry.resolve(skill)
    result = await deps.a2a.call(
        endpoint,
        skill,
        request,
        input_contract=input_contract,
        output_contract=output_contract,
        message_id=message_id,
        task_id=task_id,
        on_task=on_task,
    )
    return endpoint, result


async def delegate_notice(
    deps: GraphDeps,
    state: IncidentState,
    action: Mapping[str, Any],
    usage: Sequence[Mapping[str, Any]],
    *,
    message_id: str,
    task_id: str | None = None,
    on_task: Callable[[str], Awaitable[None]] | None = None,
    raise_unavailable: bool = False,
) -> dict[str, Any]:
    """One ``draft_notice`` delegation to comms; any failure becomes a failed action.

    ``raise_unavailable`` lets a Temporal activity retry an unreachable agent instead (its last
    attempt reports the failure); ``task_id`` and ``on_task`` resume a remote task already sent.
    """
    incident = _incident(state)
    languages = list(deps.policy.languages_for(incident["lines"]))
    request = {
        "action_id": action["action_id"],
        "incident": incident,
        "diagnosis": state["diagnosis"],
        "languages": languages,
        "channels": _channels(action["params"], deps.policy.channels),
        "budget": {"remaining_tokens": remaining_tokens(state, usage)},
    }
    try:
        endpoint, result = await call_agent(
            deps,
            "draft_notice",
            request,
            input_contract="draft-notice-input.v1",
            output_contract="notice-draft.v1",
            message_id=message_id,
            task_id=task_id,
            on_task=on_task,
        )
        _check_drafts(result.outputs, incident["incident_id"], action["action_id"], languages)
    except AgentUnavailable as error:
        if raise_unavailable:
            raise
        return _undelivered(action, languages, f"{type(error).__name__}: {error}")
    except (UntrustedAgentError, AgentRejected, InvalidAgentOutput, ContractError) as error:
        return _undelivered(action, languages, f"{type(error).__name__}: {error}")
    except Exception as error:  # noqa: BLE001 - keep diagnosis and plan; report partial
        return _undelivered(action, languages, type(error).__name__)
    entries = [{"step": "delegate_drafts", "agent": endpoint.name, "usage": result.usage}]
    ids = [draft["notice_id"] for draft in result.outputs]
    return {
        "action": {**_action(action, endpoint.name, "drafted", languages), "notice_ids": ids},
        "drafts": list(result.outputs),
        "usage": entries if result.usage is not None else [],
    }


async def delegate_proposal(
    deps: GraphDeps,
    state: IncidentState,
    action: Mapping[str, Any],
    usage: Sequence[Mapping[str, Any]],
    *,
    message_id: str,
    task_id: str | None = None,
    on_task: Callable[[str], Awaitable[None]] | None = None,
    raise_unavailable: bool = False,
) -> dict[str, Any]:
    """One ``propose_ticket`` delegation to ops; any failure becomes a failed action.

    Same contract as ``delegate_notice``: the proposal must answer THIS action of THIS incident.
    """
    incident = _incident(state)
    request = {
        "action_id": action["action_id"],
        "incident": incident,
        "diagnosis": state["diagnosis"],
        "budget": {"remaining_tokens": remaining_tokens(state, usage)},
    }
    agent = _PENDING_AGENT["propose_ticket"]
    try:
        endpoint, result = await call_agent(
            deps,
            "propose_ticket",
            request,
            input_contract="propose-ticket-input.v1",
            output_contract="ticket-proposal.v1",
            message_id=message_id,
            task_id=task_id,
            on_task=on_task,
        )
        if len(result.outputs) != 1:
            raise InvalidAgentOutput("ops-agent must return exactly one proposal")
        proposal = result.outputs[0]
        if (proposal["incident_id"], proposal["action_id"]) != (
            incident["incident_id"],
            action["action_id"],
        ):
            raise InvalidAgentOutput("the proposal answers another incident or action")
    except AgentUnavailable as error:
        if raise_unavailable:
            raise
        return _unproposed(action, agent, f"{type(error).__name__}: {error}")
    except (UntrustedAgentError, AgentRejected, InvalidAgentOutput, ContractError) as error:
        return _unproposed(action, agent, f"{type(error).__name__}: {error}")
    except Exception as error:  # noqa: BLE001 - keep diagnosis, plan and drafts; report partial
        return _unproposed(action, agent, type(error).__name__)
    entries = [{"step": "delegate_drafts", "agent": endpoint.name, "usage": result.usage}]
    return {
        "action": {
            **_action(action, endpoint.name, "proposed", []),
            "proposal_id": proposal["proposal_id"],
        },
        "proposals": [proposal],
        "usage": entries if result.usage is not None else [],
    }


def _undelivered(action: Mapping[str, Any], languages: list[str], error: str) -> dict[str, Any]:
    return {"action": _failed(action, languages, error), "drafts": [], "usage": []}


def _unproposed(action: Mapping[str, Any], agent: str, error: str) -> dict[str, Any]:
    return {"action": _failed(action, [], error, agent), "proposals": [], "usage": []}


def _result(
    tool: str, origin: str, args: Mapping[str, Any], outcome: ToolOutcome
) -> dict[str, Any]:
    return {
        "tool": tool,
        "origin": origin,
        "args": dict(args),
        "ok": outcome.ok,
        "data": outcome.data,
    }


async def _agentic_calls(
    llm: _Llm,
    session: McpSession,
    incident: Mapping[str, Any],
    known: Sequence[Mapping[str, Any]],
    offered: Sequence[Any],
) -> list[dict[str, Any]]:
    """At most ``MAX_EXTRA_TOOL_CALLS`` LLM rounds and requested calls (unknown tools included)."""
    names = {spec.name for spec in offered}
    tools = [spec.as_openai_tool() for spec in offered]
    messages: list[BaseMessage] = [
        SystemMessage(prompts.GATHER, id="sys-gather"),
        HumanMessage(
            f"{_incident_block(incident)}\nKnown context:\n{_evidence_block(known)}",
            id="ctx-gather",
        ),
    ]
    results: list[dict[str, Any]] = []
    requested = 0  # every call the LLM asks for counts, offered or not
    for _round in range(MAX_EXTRA_TOOL_CALLS):
        answer = await llm.ask(messages, tools)
        if answer is None or not answer.tool_calls:
            break
        messages.append(answer)
        for call in answer.tool_calls:
            call_id = call["id"] or f"call-{requested}"
            if requested >= MAX_EXTRA_TOOL_CALLS:
                content = "Tool budget exhausted: no more calls."
            else:
                requested += 1
                if call["name"] not in names:
                    content = "Unknown tool: only the offered read-only tools exist."
                else:
                    outcome = await session.call(call["name"], call["args"])
                    results.append(_result(call["name"], "llm", call["args"], outcome))
                    content = wrap_untrusted(compact(outcome.data), f"mesh-tools.{call['name']}")
            messages.append(ToolMessage(content, tool_call_id=call_id, id=f"tool-{call_id}"))
        if requested >= MAX_EXTRA_TOOL_CALLS:
            break
    return results


def _fallback_diagnosis(
    incident: Mapping[str, Any], results: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Low-confidence diagnosis from the feed's own enums and the deterministic tool answers."""
    statuses = [
        line
        for r in results
        if r["tool"] == "get_line_status" and r["ok"]
        for line in r["data"].get("lines", [])
        if line.get("known")
    ]
    worst = max(
        (line["status"] for line in statuses),
        key=lambda status: ("normal", "degraded", "disrupted").index(status),
        default="degraded",
    )
    delay = max((round(line["avg_delay_minutes"]) for line in statuses), default=0)
    evidence = [
        {
            "tool": r["tool"],
            "ref": f"{r['tool']}#{index}",
            "summary": f"{r['tool']} {'answered' if r['ok'] else 'failed'} ({r['origin']})",
        }
        for index, r in enumerate(results[:20])
    ] or [{"tool": "get_line_status", "ref": "unavailable", "summary": "no tool answered"}]
    lines = ", ".join(incident["lines"])[:200]
    diagnosis = {
        "incident_id": incident["incident_id"],
        "summary": (
            f"Deterministic fallback for {lines}: the source reports {incident['cause']} / "
            f"{incident['effect']}; the LLM diagnosis was unavailable or invalid."
        ),
        "probable_cause": incident["cause"],
        "cause_detail": "Cause as reported by the source feed; not analysed by the LLM.",
        "confidence": FALLBACK_CONFIDENCE,
        "affected_lines": list(incident["lines"]),
        "impact": {
            "estimated_delay_minutes": min(delay, 600),
            "service_level": _SERVICE_LEVEL[worst],
        },
        "evidence": evidence,
    }
    validate("diagnosis.v1", diagnosis)
    return diagnosis


def _fallback_plan(incident: Mapping[str, Any], policy: PolicyEngine) -> dict[str, Any]:
    """Inform passengers and nothing else: the one action that is always proportionate."""
    actions = []
    if policy.is_requestable("draft_notice") and policy.max_actions > 0:
        actions.append(
            {
                "action_id": action_id(incident["incident_id"], "draft_notice", 1),
                "skill": "draft_notice",
                "params": {},
                "rationale": "Deterministic fallback: inform passengers; a human reviews drafts.",
            }
        )
    plan = {"incident_id": incident["incident_id"], "actions": actions}
    validate("action-plan.v1", plan)
    return plan


def _channels(params: Mapping[str, Any], allowed: Sequence[str]) -> list[str]:
    wanted = params.get("channels")
    if isinstance(wanted, list) and wanted and all(channel in allowed for channel in wanted):
        return list(dict.fromkeys(wanted))
    return list(allowed)


def _action(  # workflow code too (see delegate_all)
    action: Mapping[str, Any], agent: str, status: str, languages: list[str]
) -> dict[str, Any]:
    return {
        "action_id": action["action_id"],
        "skill": action["skill"],
        "agent": agent,
        "status": status,
        "languages": languages,
        "notice_ids": [],
    }


def _failed(
    action: Mapping[str, Any], languages: list[str], error: str, agent: str = "comms-agent"
) -> dict[str, Any]:
    return {**_action(action, agent, "failed", languages), "error": error[:200]}


def _check_drafts(
    drafts: Sequence[Mapping[str, Any]], incident_id: str, action_id: str, languages: list[str]
) -> None:
    """Schema-valid is not enough: the drafts must answer THIS action, once per policy language."""
    if sorted(d["language"] for d in drafts) != sorted(languages):
        raise InvalidAgentOutput("drafts do not cover exactly the policy languages")
    if any(d["incident_id"] != incident_id or d["action_id"] != action_id for d in drafts):
        raise InvalidAgentOutput("drafts answer another incident or action")
