"""Registry of trusted A2A agents: only cards signed by pinned keys are ever used.

``config/registry.yaml`` names each agent we may delegate to (base URL, JWKS URL and the skills we
expect it to offer); the trust file (``$MESH_TRUST_FILE``, JSON ``{agent: [kid, ...]}``) pins the
keys, by RFC 7638 thumbprint, that may sign each agent's card. ``resolve(skill)`` fetches
``/.well-known/agent-card.json``, verifies its signature with ``a2a.utils.signing`` against JWKS
keys whose ``kid`` is pinned AND whose thumbprint matches that ``kid``, checks the advertised skills
and interface, and caches the result for a TTL. Everything else fails closed with
``UntrustedAgentError``: there is no trust on first use.
"""

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import urlsplit

import httpx
import yaml
from a2a.client.card_resolver import parse_agent_card
from a2a.types import AgentCard
from a2a.utils.signing import SignatureVerificationError
from google.protobuf.json_format import ParseError
from jsonschema import Draft202012Validator
from jwt import PyJWK
from jwt.exceptions import PyJWTError

from a2a_mesh.contracts import CanonicalizationError, loads_exact
from a2a_mesh.security import ALGORITHM, card_verifier, jwk_thumbprint

__all__ = [
    "CARD_PATH",
    "MAX_BODY_BYTES",
    "REGISTRY_FILE_ENV",
    "TRUST_FILE_ENV",
    "AgentConfig",
    "AgentEndpoint",
    "AgentRegistry",
    "RegistryConfig",
    "RegistryConfigError",
    "UntrustedAgentError",
    "default_registry_path",
    "load_registry_config",
    "load_trust",
]

CARD_PATH: Final = "/.well-known/agent-card.json"
MAX_BODY_BYTES: Final = 64 * 1024  # cards and JWKS are a few KiB; read no more than this
REGISTRY_FILE_ENV: Final = "MESH_REGISTRY_FILE"
TRUST_FILE_ENV: Final = "MESH_TRUST_FILE"
_KID_PATTERN: Final = "^[A-Za-z0-9_-]{43}$"  # base64url SHA-256, as RFC 7638 thumbprints are
_SLUG: Final = "^[a-z][a-z0-9-]{1,62}$"

_CONFIG_SCHEMA: Final = Draft202012Validator(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["version", "cache_ttl_seconds", "agents"],
        "properties": {
            "version": {"const": 1},
            "cache_ttl_seconds": {"type": "integer", "minimum": 0, "maximum": 86400},
            "agents": {
                "type": "object",
                "propertyNames": {"pattern": _SLUG},
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["base_url", "jwks_url", "skills"],
                    "properties": {
                        "base_url": {"type": "string", "pattern": "^https?://[^\\s/]+(/[^\\s]*)?$"},
                        "jwks_url": {"type": "string", "pattern": "^https?://[^\\s/]+/[^\\s]*$"},
                        "skills": {
                            "type": "array",
                            "minItems": 1,
                            "uniqueItems": True,
                            "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                        },
                    },
                },
            },
        },
    }
)
_TRUST_SCHEMA: Final = Draft202012Validator(
    {
        "type": "object",
        "propertyNames": {"pattern": _SLUG},
        "additionalProperties": {
            "type": "array",
            "uniqueItems": True,
            "items": {"type": "string", "pattern": _KID_PATTERN},
        },
    }
)


class RegistryConfigError(ValueError):
    """``registry.yaml`` or the trust file is missing or malformed: do not start."""


class UntrustedAgentError(Exception):
    """An agent or its card failed a trust check; the message never echoes card content."""

    def __init__(self, agent: str, reason: str) -> None:
        self.agent = agent
        self.reason = reason
        super().__init__(f"untrusted agent {agent}: {reason}")


@dataclass(frozen=True, slots=True)
class AgentConfig:
    name: str
    base_url: str
    jwks_url: str
    skills: frozenset[str]


@dataclass(frozen=True, slots=True)
class RegistryConfig:
    agents: tuple[AgentConfig, ...]
    cache_ttl_seconds: int


@dataclass(frozen=True, slots=True)
class AgentEndpoint:
    """A verified agent: where to send JSON-RPC and what it offers."""

    name: str
    url: str
    skills: frozenset[str]
    card: AgentCard


def _check(validator: Draft202012Validator, document: object, what: str) -> None:
    error = next(iter(sorted(validator.iter_errors(document), key=lambda e: list(e.path))), None)
    if error is not None:
        where = "/".join(str(token) for token in error.absolute_path) or "/"
        raise RegistryConfigError(f"malformed {what} at {where}: {error.validator}")


def default_registry_path() -> Path:
    configured = os.environ.get(REGISTRY_FILE_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "config" / "registry.yaml"


def load_registry_config(path: Path | None = None) -> RegistryConfig:
    source = path or default_registry_path()
    try:
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise RegistryConfigError(f"cannot read {source.name}: {type(error).__name__}") from error
    _check(_CONFIG_SCHEMA, document, "registry")
    valid = cast("Mapping[str, Any]", document)
    return RegistryConfig(
        tuple(
            AgentConfig(
                name, spec["base_url"].rstrip("/"), spec["jwks_url"], frozenset(spec["skills"])
            )
            for name, spec in valid["agents"].items()
        ),
        valid["cache_ttl_seconds"],
    )


def load_trust(path: Path | None = None) -> dict[str, frozenset[str]]:
    """Pinned ``kid``s per agent from ``$MESH_TRUST_FILE``; absent or malformed fails closed."""
    configured = path or (
        Path(os.environ[TRUST_FILE_ENV]) if TRUST_FILE_ENV in os.environ else None
    )
    if configured is None:
        raise RegistryConfigError(f"{TRUST_FILE_ENV} is not set: no agent can be trusted")
    try:
        document = json.loads(configured.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RegistryConfigError(f"cannot read trust file: {type(error).__name__}") from error
    _check(_TRUST_SCHEMA, document, "trust file")
    return {
        agent: frozenset(kids) for agent, kids in cast("dict[str, list[str]]", document).items()
    }


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc.lower()


class AgentRegistry:
    """Resolves skills to verified agents. Safe to share; verified cards are cached per agent."""

    def __init__(
        self,
        config: RegistryConfig,
        trust: Mapping[str, frozenset[str]],
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._config = config
        self._trust = trust
        self._http = http
        self._clock = clock
        self._timeout = timeout_seconds
        self._cache: dict[str, tuple[float, AgentEndpoint]] = {}

    def agent_for(self, skill: str) -> str:
        """The configured agent ``resolve`` would verify for ``skill`` (no network)."""
        for agent in self._config.agents:
            if skill in agent.skills:
                return agent.name
        raise UntrustedAgentError("-", f"no configured agent offers {skill}")

    async def resolve(self, skill: str) -> AgentEndpoint:
        """The first configured agent expected to offer ``skill``, verified (or cached)."""
        for agent in self._config.agents:
            if skill in agent.skills:
                endpoint = await self.verify(agent)
                if skill not in endpoint.skills:
                    raise UntrustedAgentError(agent.name, f"card does not advertise {skill}")
                return endpoint
        raise UntrustedAgentError("-", f"no configured agent offers {skill}")

    async def verify(self, agent: AgentConfig) -> AgentEndpoint:
        cached = self._cache.get(agent.name)
        now = self._clock()
        if cached is not None and cached[0] > now:
            return cached[1]
        endpoint = await self._verify(agent)
        self._cache[agent.name] = (now + self._config.cache_ttl_seconds, endpoint)
        return endpoint

    async def _get_json(self, agent: str, url: str, what: str) -> object:
        body = bytearray()
        try:
            # identity: the cap counts what is read, and httpx would inflate gzip before it.
            async with self._http.stream(
                "GET", url, timeout=self._timeout, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.status_code != httpx.codes.OK:
                    raise UntrustedAgentError(agent, f"{what} returned HTTP {response.status_code}")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise UntrustedAgentError(agent, f"{what} is content-encoded")
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise UntrustedAgentError(
                            agent, f"{what} is larger than {MAX_BODY_BYTES} B"
                        )
        except httpx.HTTPError as error:
            raise UntrustedAgentError(agent, f"{what} unreachable") from error
        try:
            return loads_exact(bytes(body))
        except CanonicalizationError as error:
            raise UntrustedAgentError(agent, f"{what} is not strict JSON") from error

    async def _pinned_keys(self, agent: AgentConfig) -> dict[str, PyJWK]:
        pinned = self._trust.get(agent.name, frozenset())
        if not pinned:
            raise UntrustedAgentError(agent.name, "no pinned keys")
        jwks = await self._get_json(agent.name, agent.jwks_url, "JWKS")
        entries = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(entries, list):
            raise UntrustedAgentError(agent.name, "JWKS has no keys")
        keys: dict[str, PyJWK] = {}
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("kid") not in pinned:
                continue
            try:
                if jwk_thumbprint(entry) != entry["kid"]:
                    continue  # a pinned kid on a different key: ignore it
                keys[entry["kid"]] = PyJWK(entry, algorithm=ALGORITHM)
            except (KeyError, TypeError, PyJWTError):
                continue
        if not keys:
            raise UntrustedAgentError(agent.name, "JWKS has no pinned key")
        return keys

    async def _verify(self, agent: AgentConfig) -> AgentEndpoint:
        keys = await self._pinned_keys(agent)
        data = await self._get_json(agent.name, agent.base_url + CARD_PATH, "agent card")
        if not isinstance(data, dict):
            raise UntrustedAgentError(agent.name, "agent card is not an object")
        try:
            card = parse_agent_card(data)
        except (ParseError, ValueError, TypeError) as error:
            raise UntrustedAgentError(agent.name, "agent card does not parse") from error
        try:
            card_verifier(keys)(card)
        except SignatureVerificationError as error:
            reason = "card is unsigned" if not card.signatures else "no valid pinned signature"
            raise UntrustedAgentError(agent.name, reason) from error
        if card.name != agent.name:
            raise UntrustedAgentError(agent.name, "card names another agent")
        advertised = frozenset(skill.id for skill in card.skills)
        if not advertised <= agent.skills:
            raise UntrustedAgentError(agent.name, "card advertises a skill that is not expected")
        return AgentEndpoint(agent.name, self._interface_url(agent, card), advertised, card)

    @staticmethod
    def _interface_url(agent: AgentConfig, card: AgentCard) -> str:
        for interface in card.supported_interfaces:
            if (
                interface.protocol_binding == "JSONRPC"
                and interface.protocol_version.split(".")[0] == "1"
                and _origin(interface.url) == _origin(agent.base_url)
            ):
                return interface.url
        raise UntrustedAgentError(
            agent.name, "no A2A 1.x JSON-RPC interface on the configured origin"
        )
