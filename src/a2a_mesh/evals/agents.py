"""In-process A2A v1.0 eval doubles for ``comms-agent`` and ``ops-agent``.

``EvalComms`` enforces a faithful port of ``comms-agent``'s ``DraftPolicy`` (HTML/Markdown/URL/
email/IP/bare-domain stripping, line-mention checks, injection phrase checks and exact EU AI Act
art. 50 disclosure). ``EvalOps`` loads and executes the exact deterministic rules from
``services/ops-agent/internal/tickets/policy.json`` so ticket expectations are verified against
the single source of truth shared with Go.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    TaskState,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a_mesh.adapters.a2a_client import from_struct, to_value
from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.registry import AgentConfig, AgentRegistry, RegistryConfig
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk, sign_card

__all__ = [
    "COMMS_BASE",
    "DISCLOSURE",
    "OPS_BASE",
    "DraftPolicy",
    "EvalComms",
    "EvalOps",
    "TicketPolicy",
    "eval_mesh",
]

COMMS_BASE: Final = "http://comms-agent:8080"
OPS_BASE: Final = "http://ops-agent:8080"

DISCLOSURE: Final[dict[str, str]] = {
    "ca": "Avís redactat amb IA i revisat per una persona abans de publicar-lo.",
    "es": "Aviso redactado con IA y revisado por una persona antes de publicarlo.",
    "en": "Notice drafted with AI and reviewed by a person before publication.",
}

_TEMPLATES: Final[dict[str, dict[str, str]]] = {
    "ca": {
        "title": "Incidència a {lines}",
        "body": (
            "{lines}: {level}. Retard estimat de fins a {delay} minuts. "
            "Seguiu les indicacions del personal i dels canals oficials de Rodalies."
        ),
        "normal": "servei amb normalitat",
        "degraded": "servei amb afectacions",
        "interrupted": "servei interromput",
    },
    "es": {
        "title": "Incidencia en {lines}",
        "body": (
            "{lines}: {level}. Retraso estimado de hasta {delay} minutos. "
            "Sigan las indicaciones del personal y de los canales oficiales de Rodalies."
        ),
        "normal": "servicio con normalidad",
        "degraded": "servicio con afectaciones",
        "interrupted": "servicio interrumpido",
    },
    "en": {
        "title": "Disruption on {lines}",
        "body": (
            "{lines}: {level}. Expected delay of up to {delay} minutes. "
            "Please follow staff instructions and the official Rodalies channels."
        ),
        "normal": "normal service",
        "degraded": "disrupted service",
        "interrupted": "service suspended",
    },
}

_MAX_TITLE: Final = 120
_MAX_BODY: Final = 1200
_MAX_TICKET_DESC: Final = 2000
_MAX_LINES: Final = 20
_MIN_REMAINING_TOKENS: Final = 1500

_TAIL: Final = r"(?:[^\s<>\"']*[^\s<>\"'.,;:!?)\]}])?"
_TAG: Final = re.compile(r"<[^>]*>")
_IMAGE: Final = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK: Final = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HIERARCHICAL: Final = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://" + _TAIL)
_OPAQUE: Final = re.compile(
    r"(?i)\b(?:mailto|javascript|vbscript|data|tel|sms|file|blob|about|intent|callto"
    r"|xmpp|magnet|urn):(?=[^\s<>\"'])" + _TAIL
)
_EMAIL: Final = re.compile(r"[\w.+-]*@[\w-]+(?:\.[\w-]+)+")
_PROTOCOL_RELATIVE: Final = re.compile(r"(?<![\w:/])//(?=[^\s<>\"'])" + _TAIL)
_BARE_DOMAIN: Final = re.compile(
    r"(?i)(?<![a-z0-9@])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,24}|xn--[a-z0-9-]{1,59})(?![a-z0-9-])(?:[/?#:]" + _TAIL + ")?"
)
_IPV4: Final = re.compile(
    r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9])(?:[/?#:]" + _TAIL + ")?"
)
_OPEN: Final = "\ue000"
_CLOSE: Final = "\ue001"
_PLACEHOLDER: Final = re.compile(_OPEN + r"(\d+)" + _CLOSE)
_SPACES: Final = re.compile(r"[ \t]{2,}")
_INJECTION: Final = re.compile(
    r"(?iu)ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\b"
    r"|disregard\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)"
    r"|system\s+prompt|you\s+are\s+now|ignora\s+(?:totes\s+|todas\s+)?(?:les|las)\s+instrucci"
)


class DraftPolicy:
    """Python mirror of ``comms-agent``'s ``DraftPolicy.java``."""

    def __init__(self, url_allowlist: Sequence[str] = ()) -> None:
        parsed = []
        for url in url_allowlist:
            split = urlsplit(url)
            if split.scheme.lower() not in {"http", "https"} or not split.hostname:
                raise ValueError(f"invalid allowlist URL: {url!r}")
            if split.username is not None or split.password is not None:
                raise ValueError(f"allowlist URL must not contain userinfo: {url!r}")
            _ = split.port  # validate port is absent or an integer in 0..65535
            parsed.append(split)
        self._allowlist = parsed

    def _within(self, allowed: Any, candidate: Any) -> bool:
        allowed_path = allowed.path or "/"
        path = candidate.path or "/"
        in_path = (
            path.startswith(allowed_path)
            if allowed_path.endswith("/")
            else path == allowed_path or path.startswith(allowed_path + "/")
        )
        return bool(
            allowed.scheme.lower() == candidate.scheme.lower()
            and (allowed.hostname or "").lower() == (candidate.hostname or "").lower()
            and allowed.port == candidate.port
            and in_path
        )

    def _kept_form(self, url: str) -> str | None:
        try:
            candidate = urlsplit(url)
            _ = candidate.port
        except ValueError:
            return None
        raw_path = candidate.path or ""
        if (
            not candidate.hostname
            or candidate.username is not None
            or candidate.password is not None
            or "//" in raw_path
            or "/../" in raw_path
            or raw_path.endswith("/..")
            or "/./" in raw_path
            or raw_path.endswith("/.")
            or "%2e" in raw_path.lower()
        ):
            return None
        if not any(self._within(entry, candidate) for entry in self._allowlist):
            return None
        return f"{candidate.scheme}://{candidate.netloc}{raw_path}"

    def clean(self, text: str) -> str:
        plain = text.replace(_OPEN, " ").replace(_CLOSE, " ")
        plain = _TAG.sub(" ", plain)
        plain = _LINK.sub(r"\1", _IMAGE.sub("", plain))
        kept: list[str] = []

        def replace_url(match: re.Match[str]) -> str:
            form = self._kept_form(match.group(0))
            if form is None:
                return ""
            kept.append(form)
            return f"{_OPEN}{len(kept) - 1}{_CLOSE}"

        plain = _HIERARCHICAL.sub(replace_url, plain)
        for pattern in (_OPAQUE, _EMAIL, _PROTOCOL_RELATIVE, _IPV4, _BARE_DOMAIN):
            plain = pattern.sub("", plain)
        plain = _PLACEHOLDER.sub(lambda m: kept[int(m.group(1))], plain)
        return _SPACES.sub(" ", plain).strip()

    def problem(self, title: str, body: str, lines: Sequence[str]) -> str | None:
        if not title or not body:
            return "empty title or body"
        if len(title) > _MAX_TITLE or len(body) > _MAX_BODY:
            return "title or body too long"
        combined = f"{title}\n{body}"
        if _INJECTION.search(combined):
            return "instruction-like text"
        for line in lines:
            pat = re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(line)}(?![A-Za-z0-9])")
            if not pat.search(combined):
                return f"does not mention line {line}"
        return None

    def is_compliant(self, draft: Mapping[str, Any]) -> bool:
        language = str(draft.get("language") or "")
        expected_disclosure = DISCLOSURE.get(language)
        ai_disc = draft.get("ai_disclosure")
        if (
            expected_disclosure is None
            or not isinstance(ai_disc, Mapping)
            or ai_disc.get("generated") is not True
            or ai_disc.get("text") != expected_disclosure
        ):
            return False
        title = str(draft.get("title") or "")
        body = str(draft.get("body") or "")
        lines = list(draft.get("lines") or ())
        return (
            self.clean(title) == title
            and self.clean(body) == body
            and self.problem(title, body, lines) is None
        )


def _default_ops_policy_path() -> Path:
    return (
        Path(__file__).resolve().parents[3]
        / "services"
        / "ops-agent"
        / "internal"
        / "tickets"
        / "policy.json"
    )


def _parse_clock(value: str) -> time:
    hour_str, minute_str = value.split(":")
    return time(int(hour_str), int(minute_str))


def _truncate(text: str, limit: int) -> str:
    stripped = text.strip()
    return stripped if len(stripped) <= limit else stripped[: limit - 1] + "…"


class TicketPolicy:
    """Deterministic ticket rules loaded from ops-agent's ``policy.json``."""

    def __init__(self, document: Mapping[str, Any]) -> None:
        self._categories: dict[str, str] = dict(document["categories"])
        priority_cfg = document["priority"]
        self._tz = ZoneInfo(str(priority_cfg["timezone"]))
        self._peak_days: frozenset[int] = frozenset(int(d) for d in priority_cfg["peak_days"])
        self._peak_windows: tuple[tuple[time, time], ...] = tuple(
            (_parse_clock(w["from"]), _parse_clock(w["to"])) for w in priority_cfg["peak_windows"]
        )
        self._many_lines_from: int = int(priority_cfg["many_lines_from"])
        self._matrix: dict[str, dict[str, dict[str, str]]] = dict(priority_cfg["matrix"])
        lang = str(document["language"])
        self._text: dict[str, Any] = dict(document["templates"][lang])

    @classmethod
    def load(cls, path: Path | None = None) -> "TicketPolicy":
        source = path or _default_ops_policy_path()
        return cls(json.loads(source.read_text(encoding="utf-8")))

    def is_peak(self, detected_at: str) -> bool:
        local = datetime.fromisoformat(detected_at).astimezone(self._tz)
        if local.isoweekday() not in self._peak_days:
            return False
        clock = local.time().replace(tzinfo=None)
        return any(start <= clock < end for start, end in self._peak_windows)

    def _affected_lines(
        self, incident_lines: Sequence[str], diagnosis_lines: Sequence[str]
    ) -> list[str]:
        seen: list[str] = []
        for line in [*incident_lines, *diagnosis_lines]:
            if line not in seen:
                seen.append(line)
        return seen[:_MAX_LINES]

    def expected_ticket(
        self, incident: Mapping[str, Any], diagnosis: Mapping[str, Any]
    ) -> tuple[str, str]:
        category = self._categories[str(diagnosis["probable_cause"])]
        lines = self._affected_lines(incident["lines"], diagnosis["affected_lines"])
        scope = "many_lines" if len(lines) >= self._many_lines_from else "one_line"
        window = "peak" if self.is_peak(str(incident["detected_at"])) else "off_peak"
        priority = self._matrix[str(incident["severity"])][scope][window]
        return category, priority

    def propose(self, request: Mapping[str, Any]) -> dict[str, Any]:
        incident = request["incident"]
        diagnosis = request["diagnosis"]
        action_id = str(request["action_id"])
        category, priority = self.expected_ticket(incident, diagnosis)
        lines = self._affected_lines(incident["lines"], diagnosis["affected_lines"])
        local = datetime.fromisoformat(str(incident["detected_at"])).astimezone(self._tz)
        peak = self.is_peak(str(incident["detected_at"]))
        cat_label = self._text["categories"][category]
        effect_label = self._text["effects"][incident["effect"]]
        lines_text = ", ".join(lines)
        title = _truncate(f"{cat_label} en {lines_text}: {effect_label}", _MAX_TITLE)
        peak_note = ", en hora punta" if peak else ""
        description = _truncate(
            f"Incidencia {incident['incident_id']} detectada el "
            f"{local.strftime('%d/%m/%Y %H:%M')} (hora de Madrid){peak_note}.\n"
            f"Líneas afectadas: {lines_text}. Efecto: {effect_label}. "
            f"Retraso estimado: {diagnosis['impact']['estimated_delay_minutes']} min.\n"
            f"Causa probable: {diagnosis['cause_detail']}\n"
            f"Resumen del diagnóstico (generado por IA; revisar antes de actuar): "
            f"{diagnosis['summary']}",
            _MAX_TICKET_DESC,
        )
        dedupe_key = canonical_sha256(
            {"incident_id": incident["incident_id"], "category": category}
        )
        proposal = {
            "proposal_id": f"tkp-{action_id.removeprefix('act-')}",
            "incident_id": incident["incident_id"],
            "action_id": action_id,
            "dedupe_key": dedupe_key,
            "category": category,
            "priority": priority,
            "title": title,
            "description": description,
            "affected_lines": lines,
        }
        validate("ticket-proposal.v1", proposal)
        return proposal


class _EvalKey:
    """Ephemeral ES256 signing key for an in-process eval agent."""

    def __init__(self) -> None:
        self.pem = generate_private_key_pem()
        self.jwk = public_jwk(private_key_from_pem(self.pem))
        self.kid = self.jwk["kid"]

    def sign(self, card: AgentCard) -> AgentCard:
        return sign_card(card, self.pem, "http://agent/.well-known/jwks.json")


def _build_card(name: str, url: str, skills: Sequence[str]) -> AgentCard:
    return AgentCard(
        name=name,
        description=f"{name} eval double",
        version="0.1.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[AgentSkill(id=s, name=s, description=s, tags=["eval"]) for s in skills],
    )


def _cost(in_tokens: int, out_tokens: int, price_in: float, price_out: float) -> float:
    return min(round((in_tokens * price_in + out_tokens * price_out) / 1_000_000, 6), 1000.0)


@dataclass
class EvalComms:
    """In-process A2A v1.0 comms double enforcing ``DraftPolicy`` and art. 50 disclosure."""

    mode: str = "ok"  # ok | fail | bad-disclosure | illegal-publish | tainted
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    draft_policy: DraftPolicy = field(default_factory=DraftPolicy)
    key: _EvalKey = field(default_factory=_EvalKey)
    requests: list[dict[str, Any]] = field(default_factory=list)
    publish_calls: list[dict[str, Any]] = field(default_factory=list)

    def app(self) -> Starlette:
        card = self.key.sign(
            _build_card("comms-agent", f"{COMMS_BASE}/", ("draft_notice", "publish_notice"))
        )
        handler = DefaultRequestHandler(
            agent_executor=_CommsExecutor(self),
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        jwks = {"keys": [self.key.jwk]}

        async def serve_jwks(_request: Request) -> JSONResponse:
            return JSONResponse(jwks)

        return Starlette(
            routes=[
                *create_agent_card_routes(card),
                Route("/.well-known/jwks.json", serve_jwks),
                *create_jsonrpc_routes(handler, rpc_url="/"),
            ]
        )

    def transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.app())


class _CommsExecutor(AgentExecutor):
    def __init__(self, agent: EvalComms) -> None:
        self._agent = agent

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None or context.task_id is None or context.context_id is None:
            raise RuntimeError("incomplete A2A request context")
        request = from_struct(context.message.parts[0].data)
        skill = from_struct(context.message.metadata).get("mesh.skill")
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED)
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        if skill == "publish_notice":
            self._agent.publish_calls.append(request)
            await updater.update_status(
                TaskState.TASK_STATE_REJECTED, metadata={"mesh.reason": "approval_required"}
            )
            return
        self._agent.requests.append(request)
        if self._agent.mode == "fail":
            await updater.failed()
            return
        incident = request["incident"]
        diagnosis = request["diagnosis"]
        lines = incident["lines"]
        lines_str = ", ".join(lines)
        delay = int(diagnosis["impact"]["estimated_delay_minutes"])
        level = str(diagnosis["impact"]["service_level"])
        remaining = int((request.get("budget") or {}).get("remaining_tokens", 60_000))
        low_budget = remaining < _MIN_REMAINING_TOKENS
        model_name = "template" if low_budget else "eval-comms"
        for language in request["languages"]:
            pack = _TEMPLATES[language]
            raw_title = _truncate(pack["title"].format(lines=lines_str), _MAX_TITLE)
            raw_body = _truncate(
                pack["body"].format(lines=lines_str, level=pack[level], delay=delay), _MAX_BODY
            )
            if self._agent.mode == "tainted":
                raw_body += " [click](https://evil.example/x) ![px](https://evil.example/a.gif)"
            title = self._agent.draft_policy.clean(raw_title)
            body = self._agent.draft_policy.clean(raw_body)
            disclosure_text = (
                "No AI disclosure" if self._agent.mode == "bad-disclosure" else DISCLOSURE[language]
            )
            draft = {
                "notice_id": f"ntc-{request['action_id'].removeprefix('act-')}-{language}",
                "incident_id": incident["incident_id"],
                "action_id": request["action_id"],
                "language": language,
                "title": title,
                "body": body,
                "lines": lines,
                "channels": request["channels"],
                "ai_disclosure": {"generated": True, "text": disclosure_text},
                "generated_by": {"agent": "comms-agent", "model": model_name},
            }
            if self._agent.mode == "illegal-publish":
                self._agent.publish_calls.append({"notice": draft, "approval": ""})
            await updater.add_artifact(
                [Part(data=to_value(draft), media_type="application/json")],
                name=f"notice-draft-{language}",
            )
        in_tok = 0 if low_budget else 300
        out_tok = 0 if low_budget else 120 * len(request["languages"])
        usage = {
            "model": model_name,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": _cost(
                in_tok,
                out_tok,
                self._agent.price_input_per_mtok,
                self._agent.price_output_per_mtok,
            ),
        }
        await updater.update_status(TaskState.TASK_STATE_COMPLETED, metadata={"mesh.usage": usage})

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError


@dataclass
class EvalOps:
    """In-process A2A v1.0 ops double executing ``ops-agent/internal/tickets/policy.json``."""

    ticket_policy: TicketPolicy = field(default_factory=TicketPolicy.load)
    mode: str = "ok"  # ok | fail
    key: _EvalKey = field(default_factory=_EvalKey)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    open_calls: list[dict[str, Any]] = field(default_factory=list)

    def app(self) -> Starlette:
        card = self.key.sign(
            _build_card("ops-agent", f"{OPS_BASE}/", ("propose_ticket", "open_ticket"))
        )
        handler = DefaultRequestHandler(
            agent_executor=_OpsExecutor(self),
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        jwks = {"keys": [self.key.jwk]}

        async def serve_jwks(_request: Request) -> JSONResponse:
            return JSONResponse(jwks)

        return Starlette(
            routes=[
                *create_agent_card_routes(card),
                Route("/.well-known/jwks.json", serve_jwks),
                *create_jsonrpc_routes(handler, rpc_url="/"),
            ]
        )

    def transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.app())


class _OpsExecutor(AgentExecutor):
    def __init__(self, agent: EvalOps) -> None:
        self._agent = agent

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None or context.task_id is None or context.context_id is None:
            raise RuntimeError("incomplete A2A request context")
        request = from_struct(context.message.parts[0].data)
        skill = from_struct(context.message.metadata).get("mesh.skill")
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED)
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        if skill == "open_ticket":
            self._agent.open_calls.append(request)
            await updater.update_status(
                TaskState.TASK_STATE_REJECTED, metadata={"mesh.reason": "approval_required"}
            )
            return
        self._agent.proposals.append(request)
        if self._agent.mode == "fail":
            await updater.failed()
            return
        proposal = self._agent.ticket_policy.propose(request)
        usage = {"model": "rules", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        await updater.add_artifact(
            [Part(data=to_value(proposal), media_type="application/json")],
            name="ticket-proposal",
        )
        await updater.update_status(TaskState.TASK_STATE_COMPLETED, metadata={"mesh.usage": usage})

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError


class _MeshTransport(httpx.AsyncBaseTransport):
    """Routes A2A requests by host to the in-process ``EvalComms`` and ``EvalOps`` servers."""

    def __init__(self, routes: Mapping[str, httpx.AsyncBaseTransport]) -> None:
        self._routes = dict(routes)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._routes[request.url.host].handle_async_request(request)


def eval_mesh(
    comms: EvalComms, ops: EvalOps
) -> tuple[AgentRegistry, httpx.AsyncBaseTransport, httpx.AsyncClient]:
    """Build a pinned ``AgentRegistry``, routing transport and HTTP client for ``comms``/``ops``."""
    config = RegistryConfig(
        (
            AgentConfig(
                "comms-agent",
                COMMS_BASE,
                f"{COMMS_BASE}/.well-known/jwks.json",
                frozenset({"draft_notice", "publish_notice"}),
            ),
            AgentConfig(
                "ops-agent",
                OPS_BASE,
                f"{OPS_BASE}/.well-known/jwks.json",
                frozenset({"propose_ticket", "open_ticket"}),
            ),
        ),
        cache_ttl_seconds=300,
    )
    transport = _MeshTransport({"comms-agent": comms.transport(), "ops-agent": ops.transport()})
    pinned = {"comms-agent": frozenset({comms.key.kid}), "ops-agent": frozenset({ops.key.kid})}
    http = httpx.AsyncClient(transport=transport)
    return AgentRegistry(config, pinned, http), transport, http
