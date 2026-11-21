import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI

from a2a_mesh.adapters.llm import (
    FAKE_MODEL,
    LlmConfigError,
    LlmSettings,
    ScriptedChatModel,
    ScriptError,
    build_chat_model,
    is_estimated,
    load_scripts,
    usage_record,
)

SCRIPT: dict[str, Any] = {
    "incident_id": "inc-1",
    "turns": {
        "gather_context": [
            {"tool_calls": [{"name": "get_weather", "args": {"line_ids": ["R1"]}}]},
            {"content": "enough", "usage": {"input_tokens": 100, "output_tokens": 7}},
        ],
        "diagnose": [{"content": "not json"}, {"json": {"summary": "ok"}}],
        "plan_actions": [{"error": "timeout"}],
        "report": [{"error": "unavailable"}],
    },
}


def _meta(node: str, incident: str = "inc-1") -> RunnableConfig:
    return {"metadata": {"incident_id": incident, "mesh_node": node}}


@pytest.fixture
def model() -> ScriptedChatModel:
    return ScriptedChatModel(scripts={"inc-1": SCRIPT})


def test_scripted_tool_loop_advances_with_the_conversation(model: ScriptedChatModel) -> None:
    first = model.bind_tools([{"type": "function"}]).invoke(
        [SystemMessage("s"), HumanMessage("h")], config=_meta("gather_context")
    )
    assert isinstance(first, AIMessage)
    assert first.tool_calls == [
        {
            "name": "get_weather",
            "args": {"line_ids": ["R1"]},
            "id": "call-gather_context-0-0",
            "type": "tool_call",
        }
    ]
    assert first.id == "ai-gather_context-0"
    assert first.usage_metadata is not None
    second = model.invoke(
        [HumanMessage("h"), first, ToolMessage("{}", tool_call_id="call-gather_context-0-0")],
        config=_meta("gather_context"),
    )
    assert second.content == "enough"
    assert second.usage_metadata == {"input_tokens": 100, "output_tokens": 7, "total_tokens": 107}


def test_scripted_json_and_repair_turns(model: ScriptedChatModel) -> None:
    first = model.invoke([HumanMessage("diagnose")], config=_meta("diagnose"))
    assert first.content == "not json"
    second = model.invoke(
        [HumanMessage("diagnose"), first, HumanMessage("fix it")], config=_meta("diagnose")
    )
    assert json.loads(str(second.content)) == {"summary": "ok"}


def test_scripted_failures(model: ScriptedChatModel) -> None:
    with pytest.raises(TimeoutError):
        model.invoke([HumanMessage("p")], config=_meta("plan_actions"))
    with pytest.raises(ConnectionError):
        model.invoke([HumanMessage("p")], config=_meta("report"))
    with pytest.raises(ScriptError):
        model.invoke([HumanMessage("p")], config=_meta("diagnose", "unknown-incident"))
    with pytest.raises(ScriptError):
        model.invoke([HumanMessage("p")])


def test_a_suffixed_incident_plays_the_script_of_its_prefix(model: ScriptedChatModel) -> None:
    answer = model.invoke([HumanMessage("d")], config=_meta("diagnose", "inc-1:rerun-7"))
    assert answer.content == "not json"
    with pytest.raises(ScriptError):
        model.invoke([HumanMessage("d")], config=_meta("diagnose", "inc-2:rerun-7"))


@pytest.mark.anyio
async def test_scripted_model_works_async(model: ScriptedChatModel) -> None:
    answer = await model.ainvoke([HumanMessage("d")], config=_meta("diagnose"))
    assert answer.content == "not json"


def test_scripts_load_by_incident_and_reject_malformed(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(json.dumps(SCRIPT), encoding="utf-8")
    assert set(load_scripts(tmp_path)) == {"inc-1"}
    (tmp_path / "b.json").write_text(json.dumps({"incident_id": "x", "turns": {"d": [{}]}}))
    with pytest.raises(LlmConfigError, match=r"b\.json"):
        load_scripts(tmp_path)


def test_settings_for_the_fake_provider(tmp_path: Path) -> None:
    settings = LlmSettings.from_env(
        {"MESH_ENV": "test", "MESH_LLM_PROVIDER": "fake", "MESH_LLM_FAKE_SCRIPTS": str(tmp_path)}
    )
    assert (settings.provider, settings.model, settings.fake_scripts_dir) == (
        "fake",
        FAKE_MODEL,
        tmp_path,
    )
    assert isinstance(build_chat_model(settings), ScriptedChatModel)
    default = LlmSettings.from_env({"MESH_ENV": "local", "MESH_LLM_PROVIDER": "fake"})
    assert default.fake_scripts_dir is not None
    assert default.fake_scripts_dir.name == "scripts"


def test_settings_for_an_openai_compatible_gateway() -> None:
    settings = LlmSettings.from_env(
        {
            "MESH_LLM_BASE_URL": "http://inferagate:8000/v1",
            "MESH_LLM_MODEL": "fast",
            "MESH_LLM_API_KEY": "k",
            "MESH_LLM_TIMEOUT_SECONDS": "12",
            "MESH_LLM_MAX_TOKENS": "256",
            "MESH_LLM_PRICE_INPUT_PER_MTOK": "0.5",
            "MESH_LLM_PRICE_OUTPUT_PER_MTOK": "1.5",
        }
    )
    model = build_chat_model(settings)
    assert isinstance(model, ChatOpenAI)
    assert (model.model_name, model.openai_api_base, model.request_timeout, model.max_tokens) == (
        "fast",
        "http://inferagate:8000/v1",
        12.0,
        256,
    )
    assert model.max_retries == 1


@pytest.mark.parametrize(
    "env",
    [
        {"MESH_LLM_PROVIDER": "ollama"},
        {"MESH_LLM_PROVIDER": "openai", "MESH_LLM_MODEL": "fast"},
        {"MESH_ENV": "test", "MESH_LLM_PROVIDER": "fake", "MESH_LLM_TIMEOUT_SECONDS": "abc"},
        {"MESH_ENV": "test", "MESH_LLM_PROVIDER": "fake", "MESH_LLM_MAX_TOKENS": "0"},
        {"MESH_ENV": "test", "MESH_LLM_PROVIDER": "fake", "MESH_LLM_PRICE_INPUT_PER_MTOK": "nan"},
    ],
)
def test_bad_settings_fail_closed(env: dict[str, str]) -> None:
    with pytest.raises(LlmConfigError):
        LlmSettings.from_env(env)


def test_settings_read_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MESH_ENV", "test")
    monkeypatch.setenv("MESH_LLM_PROVIDER", "fake")
    assert LlmSettings.from_env().provider == "fake"


@pytest.mark.parametrize("mesh_env", [None, "", "production", "staging"])
def test_the_fake_llm_is_refused_outside_local_and_test(mesh_env: str | None) -> None:
    env = {"MESH_LLM_PROVIDER": "fake"} | ({"MESH_ENV": mesh_env} if mesh_env is not None else {})
    with pytest.raises(LlmConfigError, match="allowed only in local or test"):
        LlmSettings.from_env(env)


@pytest.mark.parametrize("variable", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
def test_tracing_that_would_export_prompts_is_refused(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "true")
    with pytest.raises(LlmConfigError, match="LangSmith"):
        build_chat_model(LlmSettings("fake", FAKE_MODEL))


def test_usage_record_prices_reported_tokens() -> None:
    settings = LlmSettings("openai", "fast", price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    message = AIMessage(
        "x", usage_metadata={"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}
    )
    assert usage_record(message, settings) == {
        "model": "fast",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cost_usd": 0.002,
    }


def test_usage_record_estimates_missing_usage_from_prompt_and_answer() -> None:
    answer = AIMessage("a" * 40)
    prompt = [SystemMessage("s" * 400), HumanMessage("h" * 800)]
    record = usage_record(answer, LlmSettings("fake", FAKE_MODEL), prompt)
    assert record == {
        "model": FAKE_MODEL,
        "input_tokens": 300,
        "output_tokens": 10,
        "cost_usd": 0.0,
    }
    assert is_estimated(answer)
    reported = AIMessage(
        "x", usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    )
    assert not is_estimated(reported)
