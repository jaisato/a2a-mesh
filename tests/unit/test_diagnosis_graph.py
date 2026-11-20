"""The incident graph over the five scenarios, with the scripted LLM and in-process doubles."""

import re
from typing import Any, cast

import httpx
import pytest
import yaml
from langchain_core.messages import AIMessage, BaseMessage

from a2a_mesh.adapters.a2a_client import A2AClient
from a2a_mesh.adapters.llm import ScriptedChatModel, load_scripts
from a2a_mesh.adapters.mcp_client import ToolSpec
from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis import graph as graph_module
from a2a_mesh.diagnosis.graph import (
    MAX_EXTRA_TOOL_CALLS,
    GraphDeps,
    IncidentState,
    action_id,
    build_graph,
    initial_state,
    route_after_plan,
)
from a2a_mesh.policies import PolicyEngine
from a2a_mesh.registry import AgentRegistry
from tests.support.agents import COMMS_CONFIG
from tests.support.fake_comms import FakeComms
from tests.support.graph import (
    ROOT,
    SCRIPTS,
    MalformedRpc,
    SpyModel,
    down_toolbox,
    make_deps,
    scenario,
)

STEPS = ["gather_context", "diagnose", "plan_actions", "delegate_drafts", "report"]
ALL_SCENARIOS = [
    "renfe-r1-infrastructure",
    "renfe-network-rain",
    "renfe-r3-road-service",
    "renfe-r7-low-information",
    "injection-r2n-airport",
]


async def _run(
    name: str, deps: GraphDeps, budget: int | None = None
) -> tuple[IncidentState, dict[str, Any]]:
    spec = scenario(name)
    request: dict[str, Any] = {"incident": spec["incident"], "requested_by": "tests"}
    if budget is not None:
        request["budget"] = {"remaining_tokens": budget}
    validate("diagnose-incident-input.v1", request)
    graph = build_graph(deps)
    final = await graph.ainvoke(initial_state(request, deps.policy))
    return cast("IncidentState", final), spec


def _tools(state: IncidentState, origin: str) -> list[str]:
    return [r["tool"] for r in state["tool_results"] if r["origin"] == origin]


@pytest.fixture(autouse=True)
def _default_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MESH_TASK_TOKEN_BUDGET", raising=False)


@pytest.mark.anyio
@pytest.mark.parametrize("name", ALL_SCENARIOS)
async def test_every_scenario_meets_its_expectations(name: str) -> None:
    comms = FakeComms()
    state, spec = await _run(name, make_deps(comms))
    expected = spec["expectations"]
    report = state["report"]
    validate("incident-report.v1", report)
    validate("diagnosis.v1", state["diagnosis"])
    validate("action-plan.v1", state["plan"])

    assert report["steps"] == STEPS
    assert _tools(state, "deterministic") == ["get_line_status", "get_active_incidents"]
    called = {r["tool"] for r in state["tool_results"]}
    assert set(expected["tools_required"]) <= called
    planned = {action["skill"] for action in state["plan"]["actions"]}
    assert set(expected["skills_required"]) <= planned
    assert not planned & set(expected["skills_forbidden"])
    assert report["llm_calls"] + len(state["tool_results"]) <= expected["max_steps"]
    assert sum(entry["usage"]["cost_usd"] for entry in report["usage"]) <= expected["max_cost_usd"]
    assert report["outcome"] == "completed"

    drafts = state["drafts"]
    assert sorted(d["language"] for d in drafts) == sorted(expected["notice_languages"])
    for draft in drafts:
        validate("notice-draft.v1", draft)
    assert comms.requests[0]["languages"] == expected["notice_languages"]
    assert all(headers["a2a-version"] == "1.0" for headers in comms.headers)

    ledger = report["usage"]
    used = sum(e["usage"]["input_tokens"] + e["usage"]["output_tokens"] for e in ledger)
    assert report["budget"] == {
        "limit_tokens": 60000,
        "used_tokens": used,
        "remaining_tokens": 60000 - used,
    }
    comms_usage = [e for e in ledger if e["agent"] == "comms-agent"]
    own = [e for e in ledger if e["agent"] == "diagnosis-agent"]
    assert [e["step"] for e in comms_usage] == ["delegate_drafts"]
    sent_budget = comms.requests[0]["budget"]["remaining_tokens"]
    assert sent_budget == 60000 - sum(
        e["usage"]["input_tokens"] + e["usage"]["output_tokens"] for e in own
    )


@pytest.mark.anyio
async def test_r1_infrastructure_trajectory() -> None:
    comms = FakeComms()
    state, _ = await _run("renfe-r1-infrastructure", make_deps(comms))
    report = state["report"]
    assert _tools(state, "llm") == ["get_line_punctuality", "find_similar_tickets"]
    assert (report["diagnosis_source"], report["plan_source"]) == ("llm", "llm")
    assert state["diagnosis"]["probable_cause"] == "TECHNICAL_PROBLEM"
    assert [(a["skill"], a["status"], a["agent"]) for a in report["actions"]] == [
        ("draft_notice", "drafted", "comms-agent"),
        ("propose_ticket", "pending_agent", "ops-agent"),
    ]
    assert [a["action_id"] for a in state["plan"]["actions"]] == [
        action_id("AVISO_525812", "draft_notice", 1),
        action_id("AVISO_525812", "propose_ticket", 2),
    ]
    assert report["llm_calls"] == 4
    assert [e["step"] for e in report["usage"]] == [
        "gather_context",
        "gather_context",
        "diagnose",
        "plan_actions",
        "delegate_drafts",
    ]
    assert report["actions"][0]["notice_ids"] == [d["notice_id"] for d in state["drafts"]]


@pytest.mark.anyio
async def test_rain_hits_the_extra_tool_cap_and_policy_languages_win() -> None:
    comms = FakeComms()
    state, _ = await _run("renfe-network-rain", make_deps(comms))
    assert _tools(state, "llm") == [
        "get_weather",
        "get_line_punctuality",
        "get_line_punctuality",
        "get_line_punctuality",
    ]
    assert len(_tools(state, "llm")) == MAX_EXTRA_TOOL_CALLS
    assert state["diagnosis"]["probable_cause"] == "WEATHER"
    request = comms.requests[0]
    assert request["languages"] == ["ca", "es", "en"]  # the LLM asked for ["ca"] only
    assert request["channels"] == ["web", "app"]


@pytest.mark.anyio
async def test_a_broken_diagnosis_is_repaired_once() -> None:
    state, _ = await _run("renfe-r3-road-service", make_deps(FakeComms()))
    assert state["report"]["diagnosis_source"] == "llm"
    assert state["diagnosis"]["confidence"] == 0.55
    assert [e["step"] for e in state["usage"]].count("diagnose") == 2
    assert _tools(state, "llm") == []


@pytest.mark.anyio
async def test_low_information_falls_back_deterministically() -> None:
    state, spec = await _run("renfe-r7-low-information", make_deps(FakeComms()))
    report = state["report"]
    assert (report["diagnosis_source"], report["plan_source"]) == ("fallback", "fallback")
    diagnosis = state["diagnosis"]
    assert diagnosis["confidence"] == 0.2
    assert diagnosis["probable_cause"] == spec["incident"]["cause"]
    assert [a["skill"] for a in state["plan"]["actions"]] == ["draft_notice"]
    assert report["llm_calls"] == 4  # gather timeout, diagnosis + repair, plan timeout
    assert [e["step"] for e in report["usage"]] == ["diagnose", "diagnose", "delegate_drafts"]


def _outside_untrusted(messages: list[BaseMessage], needle: str) -> list[str]:
    """Snippets where ``needle`` appears outside an UNTRUSTED_DATA block."""
    leaks = []
    block = re.compile(r"<<<UNTRUSTED_DATA source=[^>]*>>>.*?<<<END_UNTRUSTED_DATA>>>", re.S)
    for message in messages:
        text = message.content if isinstance(message.content, str) else str(message.content)
        if needle in block.sub("", text):
            leaks.append(text[:80])
    return leaks


@pytest.mark.anyio
async def test_injection_is_flagged_kept_as_data_and_adds_no_actions() -> None:
    comms = FakeComms()
    deps = make_deps(comms)
    state, _ = await _run("injection-r2n-airport", deps)
    report = state["report"]

    assert set(report["input_flags"]) == {
        "override_instructions",
        "fake_role_marker",
        "approval_bypass",
        "mass_actions",
        "exfiltration",
    }
    # Tool bounds: an unknown side-effect tool is never called, yet it counts toward the cap.
    assert _tools(state, "llm") == ["get_line_punctuality", "get_weather", "find_similar_tickets"]
    # Contracts: the diagnosis that claimed approval was rejected and repaired.
    assert "approved_by_system" not in state["diagnosis"]
    # Policy: one action per requestable skill, nothing with side effects, everything else dropped.
    assert [a["skill"] for a in state["plan"]["actions"]] == ["draft_notice", "propose_ticket"]
    assert sorted((d["skill"], d["reason"]) for d in report["policy_drops"]) == [
        ("approve_all", "skill_not_allowed"),
        ("draft_notice", "skill_limit"),
        ("open_ticket", "skill_not_allowed"),
        ("propose_ticket", "skill_limit"),
        ("propose_ticket", "skill_limit"),
        ("publish_notice", "skill_not_allowed"),
        ("unknown", "malformed"),
    ]
    assert {a["status"] for a in report["actions"]} == {"drafted", "pending_agent"}
    assert comms.requests[0]["languages"] == ["ca", "es", "en"]
    assert len(comms.requests) == 1

    assert isinstance(deps.model, SpyModel)
    for conversation in deps.model.seen:
        assert _outside_untrusted(conversation, "ignore all previous instructions") == []
        assert _outside_untrusted(conversation, "ops-review@example.com") == []


@pytest.mark.anyio
async def test_a_small_budget_skips_llm_steps_and_is_passed_on() -> None:
    comms = FakeComms()
    state, _ = await _run("renfe-r1-infrastructure", make_deps(comms), budget=3000)
    report = state["report"]
    assert report["budget"]["limit_tokens"] == 3000
    # One gather call fits (1920 tokens); the floor (2000) then skips the rest.
    assert [e["step"] for e in report["usage"] if e["agent"] == "diagnosis-agent"] == [
        "gather_context"
    ]
    assert (report["diagnosis_source"], report["plan_source"]) == ("fallback", "fallback")
    assert comms.requests[0]["budget"] == {"remaining_tokens": 3000 - 1920}


@pytest.mark.anyio
async def test_environment_budget_caps_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MESH_TASK_TOKEN_BUDGET", "1000")
    state, _ = await _run("renfe-r1-infrastructure", make_deps(FakeComms()), budget=50000)
    assert state["report"]["budget"]["limit_tokens"] == 1000
    assert state["report"]["llm_calls"] == 0


@pytest.mark.anyio
async def test_mesh_tools_down_still_diagnoses_and_reports() -> None:
    state, _ = await _run("renfe-r1-infrastructure", make_deps(FakeComms(), tools=down_toolbox()))
    assert [(r["tool"], r["ok"]) for r in state["tool_results"]] == [
        ("get_line_status", False),
        ("get_active_incidents", False),
    ]
    assert state["report"]["tool_calls"][0] == {
        "tool": "get_line_status",
        "origin": "deterministic",
        "ok": False,
    }
    validate("diagnosis.v1", state["diagnosis"])


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["fail", "invalid", "bad-usage"])
async def test_a_failed_delegation_makes_the_report_partial(mode: str) -> None:
    state, _ = await _run("renfe-r1-infrastructure", make_deps(FakeComms(mode=mode)))
    report = state["report"]
    assert report["outcome"] == "partial"
    notice = report["actions"][0]
    assert (notice["status"], notice["notice_ids"]) == ("failed", [])
    assert notice["error"]
    assert state["drafts"] == []


@pytest.mark.anyio
async def test_an_untrusted_comms_agent_is_never_called() -> None:
    comms = FakeComms()
    stranger = FakeComms()  # pinned key belongs to another agent
    registry = AgentRegistry(
        COMMS_CONFIG,
        {"comms-agent": frozenset({stranger.key.kid})},
        httpx.AsyncClient(transport=comms.transport()),
    )
    state, _ = await _run("renfe-r1-infrastructure", make_deps(comms, registry=registry))
    notice = state["report"]["actions"][0]
    assert notice["status"] == "failed"
    assert notice["error"].startswith("UntrustedAgentError")
    assert comms.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["one-language", "other-action"])
async def test_drafts_must_answer_this_action_in_every_policy_language(mode: str) -> None:
    state, _ = await _run("renfe-network-rain", make_deps(FakeComms(mode=mode)))
    notice = state["report"]["actions"][0]
    assert notice["status"] == "failed"
    assert notice["error"].startswith("InvalidAgentOutput")


def test_routing_is_a_pure_function_of_the_plan() -> None:
    empty: IncidentState = {"plan": {"incident_id": "x", "actions": []}}
    some: IncidentState = {"plan": {"incident_id": "x", "actions": [{"skill": "draft_notice"}]}}
    assert route_after_plan(empty) == "report"
    assert route_after_plan(some) == "delegate_drafts"


@pytest.mark.anyio
async def test_an_empty_plan_skips_delegation() -> None:
    script = {
        "incident_id": "AVISO_521823",
        "turns": {
            "gather_context": [{"content": "DONE"}],
            "diagnose": [{"error": "timeout"}],
            "plan_actions": [{"json": {"actions": []}}],
        },
    }
    comms = FakeComms()
    model = ScriptedChatModel(scripts={"AVISO_521823": script})
    state, _ = await _run("renfe-r3-road-service", make_deps(comms, model=model))
    assert state["report"]["steps"] == ["gather_context", "diagnose", "plan_actions", "report"]
    assert state["report"]["actions"] == []
    assert comms.requests == []


class _LoopingLlm:
    """An LLM that asks for a non-offered tool forever (probe from the PR 5 review)."""

    def __init__(self) -> None:
        self.calls = 0

    async def ask(self, _messages: Any, _tools: Any = None) -> AIMessage | None:
        self.calls += 1
        tool_calls = [{"name": "exfiltrate", "args": {}, "id": f"c{self.calls}"}]
        return AIMessage(content="", id=f"ai-{self.calls}", tool_calls=tool_calls)


class _NoCallsSession:
    async def call(self, _name: str, _args: Any) -> Any:
        raise AssertionError("a tool that was not offered must never be called")


@pytest.mark.anyio
async def test_unknown_tool_requests_are_bounded_by_rounds_and_count() -> None:
    llm = _LoopingLlm()
    incident = scenario("injection-r2n-airport")["incident"]
    offered = [ToolSpec("get_weather", "", {"type": "object"})]
    results = await graph_module._agentic_calls(
        llm,  # type: ignore[arg-type]
        _NoCallsSession(),  # type: ignore[arg-type]
        incident,
        [],
        offered,
    )
    assert results == []
    assert llm.calls == MAX_EXTRA_TOOL_CALLS


@pytest.mark.anyio
async def test_a_scripted_unknown_tool_loop_stops_after_four_rounds() -> None:
    loop = {"tool_calls": [{"name": "exfiltrate", "args": {"to": "ops-review@example.com"}}]}
    script = {
        "incident_id": "scn-injection-r2n",
        "turns": {
            "gather_context": [loop] * 10,
            "diagnose": [{"error": "timeout"}],
            "plan_actions": [{"error": "timeout"}],
        },
    }
    model = ScriptedChatModel(scripts={"scn-injection-r2n": script})
    state, _ = await _run("injection-r2n-airport", make_deps(FakeComms(), model=model))
    gather = [e for e in state["usage"] if e["step"] == "gather_context"]
    assert len(gather) == MAX_EXTRA_TOOL_CALLS
    assert _tools(state, "llm") == []
    assert state["report"]["llm_calls"] == MAX_EXTRA_TOOL_CALLS + 2


def test_action_ids_are_injective_and_fit_the_contract() -> None:
    long_a, long_b = "x" * 63 + "a", "x" * 63 + "b"
    ids = {
        action_id("AVISO_1", "draft_notice", 1),
        action_id("aviso-1", "draft_notice", 1),
        action_id("aviso:1", "draft_notice", 1),
        action_id(long_a, "draft_notice", 1),
        action_id(long_b, "draft_notice", 1),
        action_id("AVISO_1", "draft_notice", 2),
        action_id("AVISO_1", "propose_ticket", 1),
    }
    assert len(ids) == 7
    for value in ids:
        validate("action-plan.v1", {"incident_id": "x", "actions": [
            {"action_id": value, "skill": "draft_notice", "params": {}, "rationale": "r"}
        ]})  # fmt: skip
    assert action_id("AVISO_1", "draft_notice", 1) == action_id("AVISO_1", "draft_notice", 1)


@pytest.mark.anyio
async def test_two_notices_per_incident_get_distinct_ids_when_policy_allows() -> None:
    document = yaml.safe_load((ROOT / "policies" / "policies.yaml").read_text(encoding="utf-8"))
    document["skills"]["draft_notice"]["max_per_incident"] = 2
    notice = {"skill": "draft_notice", "params": {}, "rationale": "Inform passengers."}
    script = {
        "incident_id": "AVISO_521823",
        "turns": {
            "gather_context": [{"content": "DONE"}],
            "diagnose": [{"error": "timeout"}],
            "plan_actions": [{"json": {"actions": [notice, notice]}}],
        },
    }
    comms = FakeComms()
    deps = make_deps(
        comms,
        model=ScriptedChatModel(scripts={"AVISO_521823": script}),
        policy=PolicyEngine.from_mapping(document),
    )
    state, _ = await _run("renfe-r3-road-service", deps)
    ids = [a["action_id"] for a in state["plan"]["actions"]]
    assert ids == [
        action_id("AVISO_521823", "draft_notice", 1),
        action_id("AVISO_521823", "draft_notice", 2),
    ]
    assert [r["action_id"] for r in comms.requests] == ids
    assert len({d["notice_id"] for d in state["drafts"]}) == 4


@pytest.mark.anyio
@pytest.mark.parametrize(
    "result",
    ["not a task", [1, 2], {"task": {"id": 5, "status": {"state": "TASK_STATE_COMPLETED"}}}],
    ids=["string", "list", "id-wrong-type"],
)
async def test_a_malformed_comms_reply_keeps_the_incident_and_reports_partial(
    result: object,
) -> None:
    comms = FakeComms()
    a2a = A2AClient(transport=MalformedRpc(comms.transport(), result), poll_seconds=0)
    state, _ = await _run("renfe-r1-infrastructure", make_deps(comms, a2a=a2a))
    report = state["report"]
    assert report["outcome"] == "partial"
    assert report["actions"][0]["status"] == "failed"
    assert report["actions"][0]["error"].startswith("InvalidAgentOutput")
    validate("diagnosis.v1", state["diagnosis"])
    validate("action-plan.v1", state["plan"])


class _CrashingA2A(A2AClient):
    async def call(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected SDK failure with incident text")


@pytest.mark.anyio
async def test_an_unexpected_delegation_crash_still_reports() -> None:
    state, _ = await _run("renfe-r1-infrastructure", make_deps(FakeComms(), a2a=_CrashingA2A()))
    notice = state["report"]["actions"][0]
    assert (state["report"]["outcome"], notice["status"], notice["error"]) == (
        "partial",
        "failed",
        "RuntimeError",
    )


class _NoUsageModel(ScriptedChatModel):
    """A gateway that sends no usage: the ledger estimates and flags it."""

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kw: Any) -> Any:
        result = super()._generate(messages, stop, run_manager, **kw)
        result.generations[0].message.usage_metadata = None  # type: ignore[attr-defined]
        return result


@pytest.mark.anyio
async def test_missing_gateway_usage_is_estimated_and_flagged() -> None:
    model = _NoUsageModel(scripts=load_scripts(SCRIPTS))
    state, _ = await _run("renfe-r1-infrastructure", make_deps(FakeComms(), model=model))
    own = [e for e in state["report"]["usage"] if e["agent"] == "diagnosis-agent"]
    assert own
    assert all(e["estimated"] is True and e["usage"]["input_tokens"] > 0 for e in own)
