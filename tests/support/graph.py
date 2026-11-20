"""Wire the diagnosis graph to in-process doubles: scripted LLM, mesh-tools and a2a-sdk comms."""

import json
from pathlib import Path
from typing import Any

import httpx
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import Field

from a2a_mesh.adapters.a2a_client import A2AClient
from a2a_mesh.adapters.llm import FAKE_MODEL, LlmSettings, ScriptedChatModel, load_scripts
from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.diagnosis.graph import GraphDeps
from a2a_mesh.policies import load_policy
from a2a_mesh.registry import AgentRegistry
from a2a_mesh.tools.server import build_server
from a2a_mesh.tools.world import RecordedWorld
from tests.support.agents import comms_registry
from tests.support.fake_comms import FakeComms

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "evals" / "scripts"
SCENARIOS = ROOT / "evals" / "scenarios"


class SpyModel(ScriptedChatModel):
    """The scripted model, recording every conversation it is sent."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.seen.append(list(messages))
        return super()._generate(messages, stop, run_manager, **kwargs)


def scenario(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((SCENARIOS / f"{name}.json").read_text(encoding="utf-8"))
    return loaded


def make_deps(
    comms: FakeComms,
    *,
    model: BaseChatModel | None = None,
    tools: McpToolbox | None = None,
    registry: AgentRegistry | None = None,
) -> GraphDeps:
    transport = comms.transport()
    return GraphDeps(
        model=model or SpyModel(scripts=load_scripts(SCRIPTS)),
        llm=LlmSettings("fake", FAKE_MODEL),
        tools=tools or McpToolbox(build_server(RecordedWorld(ROOT / "data" / "world"))),
        registry=registry or comms_registry(comms, transport),
        a2a=A2AClient(transport=transport, poll_seconds=0),
        policy=load_policy(),
    )


def unreachable_transport() -> httpx.MockTransport:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    return httpx.MockTransport(refuse)
