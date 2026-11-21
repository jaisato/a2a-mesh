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
from a2a_mesh.policies import PolicyEngine, load_policy
from a2a_mesh.registry import AgentRegistry
from a2a_mesh.tools.server import build_server
from a2a_mesh.tools.world import RecordedWorld
from tests.support.agents import comms_registry, mesh_registry, mesh_transport
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps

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
    ops: FakeOps | None = None,
    model: BaseChatModel | None = None,
    tools: McpToolbox | None = None,
    registry: AgentRegistry | None = None,
    a2a: A2AClient | None = None,
    policy: PolicyEngine | None = None,
) -> GraphDeps:
    """The graph's doubles; with ``ops`` both agents answer through one routing transport."""
    transport: httpx.AsyncBaseTransport = (
        comms.transport() if ops is None else mesh_transport(comms, ops)
    )
    default_registry = (
        comms_registry(comms, transport) if ops is None else mesh_registry(comms, ops, transport)
    )
    return GraphDeps(
        model=model or SpyModel(scripts=load_scripts(SCRIPTS)),
        llm=LlmSettings("fake", FAKE_MODEL),
        tools=tools or McpToolbox(build_server(RecordedWorld(ROOT / "data" / "world"))),
        registry=registry or default_registry,
        a2a=a2a or A2AClient(transport=transport, poll_seconds=0),
        policy=policy or load_policy(),
    )


class _RefusingTransport:
    """An MCP transport whose connection fails at once: no socket is opened."""

    async def __aenter__(self) -> Any:
        raise ConnectionError("mesh-tools unreachable")

    async def __aexit__(self, *_exc: object) -> None:
        return None


def down_toolbox() -> McpToolbox:
    return McpToolbox(_RefusingTransport(), mode="2026-07-28")


class MalformedRpc(httpx.AsyncBaseTransport):
    """Serves the comms card and JWKS, but answers every JSON-RPC call with a non-Task result."""

    def __init__(self, inner: httpx.AsyncBaseTransport, result: object) -> None:
        self._inner = inner
        self._result = result

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            return await self._inner.handle_async_request(request)
        body = json.loads(await request.aread())
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": self._result}
        )
