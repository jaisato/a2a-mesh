"""The diagnosis agent's chat model: an OpenAI-compatible gateway or a deterministic script.

``MESH_LLM_PROVIDER=openai`` builds ``langchain_openai.ChatOpenAI`` against ``MESH_LLM_BASE_URL``
(inferagate by default, Gemini's OpenAI endpoint as an alternative) with ``MESH_LLM_API_KEY``,
``MESH_LLM_MODEL``, a timeout and a token cap. ``MESH_LLM_PROVIDER=fake`` builds
``ScriptedChatModel``, which replays per-incident scripts (``evals/scripts/*.json``) so CI and the
offline compose stack are deterministic: it answers tool calls, JSON (structured output), plain
text, timeouts and invalid output, choosing the turn from the call's metadata and the number of
model turns already in the conversation, never from hidden state. The split mirrors pregunta-dades
``adapters/llm_router.py`` (deterministic stub vs OpenAI-compatible gateway).

Prompts and completions are never logged here, and LangSmith tracing (which would export them) is
refused at build time.
"""

import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from jsonschema import Draft202012Validator
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from a2a_mesh.security import ProductionGuardError, require_test_env

__all__ = [
    "FAKE_MODEL",
    "LlmConfigError",
    "LlmSettings",
    "ScriptError",
    "ScriptedChatModel",
    "build_chat_model",
    "is_estimated",
    "load_scripts",
    "usage_record",
]

FAKE_MODEL: Final = "fake-scripted"
_TRACING_ENV: Final = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")
_CHARS_PER_TOKEN: Final = 4
_MAX_TOKENS: Final = 10_000_000

_TURN = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "content": {"type": "string", "maxLength": 20000},
        "json": {},
        "tool_calls": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "args"],
                "properties": {
                    "name": {"type": "string", "maxLength": 64},
                    "args": {"type": "object"},
                },
            },
        },
        "error": {"enum": ["timeout", "unavailable"]},
        "usage": {
            "type": "object",
            "additionalProperties": False,
            "required": ["input_tokens", "output_tokens"],
            "properties": {
                "input_tokens": {"type": "integer", "minimum": 0, "maximum": _MAX_TOKENS},
                "output_tokens": {"type": "integer", "minimum": 0, "maximum": _MAX_TOKENS},
            },
        },
    },
    "minProperties": 1,
}
_SCRIPT: Final = Draft202012Validator(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["incident_id", "turns"],
        "properties": {
            "incident_id": {"type": "string", "maxLength": 64},
            "description": {"type": "string", "maxLength": 500},
            "turns": {
                "type": "object",
                "propertyNames": {"pattern": "^[a-z_]{1,32}$"},
                "additionalProperties": {"type": "array", "maxItems": 20, "items": _TURN},
            },
        },
    }
)


class LlmConfigError(ValueError):
    """The LLM settings are incomplete or unsafe: do not start."""


class ScriptError(RuntimeError):
    """The scripted model has no turn for this call (unknown incident, node or turn)."""


@dataclass(frozen=True, slots=True)
class LlmSettings:
    provider: Literal["openai", "fake"]
    model: str
    base_url: str = ""
    api_key: str = ""
    timeout_seconds: float = 30.0
    max_tokens: int = 1024
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    fake_scripts_dir: Path | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LlmSettings":
        values = os.environ if env is None else env
        provider = values.get("MESH_LLM_PROVIDER", "openai")
        try:
            timeout = float(values.get("MESH_LLM_TIMEOUT_SECONDS", "30"))
            max_tokens = int(values.get("MESH_LLM_MAX_TOKENS", "1024"))
            price_in = float(values.get("MESH_LLM_PRICE_INPUT_PER_MTOK", "0"))
            price_out = float(values.get("MESH_LLM_PRICE_OUTPUT_PER_MTOK", "0"))
        except ValueError as error:
            raise LlmConfigError("MESH_LLM_* numbers are malformed") from error
        if not (0 < timeout <= 600 and 0 < max_tokens <= 100_000):
            raise LlmConfigError("MESH_LLM_TIMEOUT_SECONDS or MESH_LLM_MAX_TOKENS out of range")
        if not all(math.isfinite(p) and 0 <= p <= 1000 for p in (price_in, price_out)):
            raise LlmConfigError("MESH_LLM_PRICE_* must be between 0 and 1000 USD per Mtok")
        if provider == "fake":
            try:
                require_test_env("MESH_LLM_PROVIDER=fake", values)
            except ProductionGuardError as error:
                raise LlmConfigError(str(error)) from error
            scripts = values.get("MESH_LLM_FAKE_SCRIPTS")
            return cls(
                "fake",
                FAKE_MODEL,
                timeout_seconds=timeout,
                max_tokens=max_tokens,
                fake_scripts_dir=Path(scripts) if scripts else _default_scripts_dir(),
            )
        if provider != "openai":
            raise LlmConfigError("MESH_LLM_PROVIDER must be 'openai' or 'fake'")
        base_url, model = values.get("MESH_LLM_BASE_URL", ""), values.get("MESH_LLM_MODEL", "")
        if not base_url or not model:
            raise LlmConfigError("MESH_LLM_BASE_URL and MESH_LLM_MODEL are required for openai")
        return cls(
            "openai",
            model,
            base_url,
            values.get("MESH_LLM_API_KEY", ""),
            timeout,
            max_tokens,
            price_in,
            price_out,
        )


def _default_scripts_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "evals" / "scripts"


def load_scripts(directory: Path) -> dict[str, dict[str, Any]]:
    """Every ``*.json`` script of ``directory``, keyed by incident id; malformed ones fail."""
    scripts: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        error = next(iter(_SCRIPT.iter_errors(document)), None)
        if error is not None:
            raise LlmConfigError(f"malformed LLM script {path.name}: {error.validator}")
        scripts[document["incident_id"]] = document
    return scripts


def _text(message: BaseMessage) -> str:
    content = message.content
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


class ScriptedChatModel(BaseChatModel):
    """A deterministic chat model that plays ``turns[node][i]`` of the incident's script.

    The graph passes ``incident_id`` and ``mesh_node`` in the run metadata; ``i`` is the number of
    AI messages already in the conversation, so a repair retry or a tool loop gets the next turn
    and a replay of the same input gets the same answer. An incident id ``<scripted id>:<suffix>``
    plays the script of ``<scripted id>``, so a check can rerun a scenario as a new incident (a new
    workflow id) without a copy of its script.
    """

    scripts: dict[str, dict[str, Any]]
    model_name: str = FAKE_MODEL

    @property
    def _llm_type(self) -> str:
        return "mesh-scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Runnable[Any, AIMessage]:
        """Tools are accepted (and ignored): the script already says which ones to call."""
        return self.bind(tools=list(tools), **kwargs)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,  # noqa: ARG002 - BaseChatModel signature
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,  # noqa: ARG002 - bound tools and response_format are ignored
    ) -> ChatResult:
        metadata = run_manager.metadata if run_manager is not None else {}
        incident, node = str(metadata.get("incident_id", "")), str(metadata.get("mesh_node", ""))
        index = sum(isinstance(message, AIMessage) for message in messages)
        script = self.scripts.get(incident) or self.scripts.get(incident.partition(":")[0], {})
        turns = script.get("turns", {}).get(node, [])
        if index >= len(turns):
            raise ScriptError(f"no scripted turn {index} for node {node}")
        turn = turns[index]
        if turn.get("error") == "timeout":
            raise TimeoutError("scripted LLM timeout")
        if turn.get("error") == "unavailable":
            raise ConnectionError("scripted LLM unavailable")
        content = (
            json.dumps(turn["json"], ensure_ascii=False)
            if "json" in turn
            else turn.get("content", "")
        )
        tool_calls = [
            {"name": call["name"], "args": call["args"], "id": f"call-{node}-{index}-{position}"}
            for position, call in enumerate(turn.get("tool_calls", []))
        ]
        usage = turn.get("usage") or {
            "input_tokens": sum(len(_text(m)) for m in messages) // _CHARS_PER_TOKEN,
            "output_tokens": (len(content) + 40 * len(tool_calls)) // _CHARS_PER_TOKEN,
        }
        message = AIMessage(
            content=content,
            tool_calls=tool_calls,
            id=f"ai-{node}-{index}",
            usage_metadata={
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "total_tokens": usage["input_tokens"] + usage["output_tokens"],
            },
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def build_chat_model(settings: LlmSettings) -> BaseChatModel:
    """The configured chat model; refuses LangSmith tracing, which would export prompts."""
    if any(os.environ.get(name, "").lower() in {"1", "true", "yes"} for name in _TRACING_ENV):
        raise LlmConfigError("LangSmith tracing would export prompts and completions; disable it")
    if settings.provider == "fake":
        directory = settings.fake_scripts_dir or _default_scripts_dir()
        return ScriptedChatModel(scripts=load_scripts(directory), model_name=FAKE_MODEL)
    return ChatOpenAI(
        model=settings.model,
        base_url=settings.base_url,
        api_key=SecretStr(settings.api_key or "unused"),
        timeout=settings.timeout_seconds,
        max_completion_tokens=settings.max_tokens,
        max_retries=1,
        temperature=0,
    )


def usage_record(
    message: AIMessage, settings: LlmSettings, prompt: Sequence[BaseMessage] = ()
) -> dict[str, Any]:
    """The ``usage.v1`` record of one model answer.

    When the gateway sends no ``usage_metadata`` both sides are estimated at one token per four
    characters (prompt and answer text); ``is_estimated`` tells the ledger so.
    """
    metadata = message.usage_metadata
    if metadata is not None:
        input_tokens, output_tokens = metadata["input_tokens"], metadata["output_tokens"]
    else:
        input_tokens = sum(len(_text(m)) for m in prompt) // _CHARS_PER_TOKEN
        output_tokens = len(_text(message)) // _CHARS_PER_TOKEN
    input_tokens = min(max(input_tokens, 0), _MAX_TOKENS)
    output_tokens = min(max(output_tokens, 0), _MAX_TOKENS)
    cost = (
        input_tokens * settings.price_input_per_mtok
        + output_tokens * settings.price_output_per_mtok
    ) / 1_000_000
    return {
        "model": settings.model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": min(round(cost, 6), 1000.0),  # micro-dollars
    }


def is_estimated(message: AIMessage) -> bool:
    """Whether ``usage_record`` had to estimate this answer's tokens."""
    return message.usage_metadata is None
