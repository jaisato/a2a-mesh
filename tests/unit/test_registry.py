import gzip
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from a2a.types import AgentCard

from a2a_mesh.registry import (
    AgentConfig,
    AgentRegistry,
    RegistryConfig,
    RegistryConfigError,
    UntrustedAgentError,
    default_registry_path,
    load_registry_config,
    load_trust,
)
from tests.support.cards import TestKey, build_card, card_bytes, jwks_bytes

BASE = "http://comms-agent:8080"
JWKS = f"{BASE}/.well-known/jwks.json"
CARD = f"{BASE}/.well-known/agent-card.json"
CONFIG = RegistryConfig(
    (AgentConfig("comms-agent", BASE, JWKS, frozenset({"draft_notice", "publish_notice"})),),
    cache_ttl_seconds=60,
)

type Routes = dict[str, Callable[[], httpx.Response]]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _ok(body: bytes) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, content=body)


def _registry(
    routes: Routes, trust: dict[str, frozenset[str]], clock: Clock | None = None
) -> tuple[AgentRegistry, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return routes[str(request.url)]()

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AgentRegistry(CONFIG, trust, http, clock=clock or Clock()), seen


@pytest.fixture
def key() -> TestKey:
    return TestKey()


def _card(
    skills: list[str] | None = None, url: str = f"{BASE}/", name: str = "comms-agent"
) -> AgentCard:
    return build_card(name, url, skills or ["draft_notice", "publish_notice"])


@pytest.mark.anyio
async def test_a_card_signed_by_a_pinned_key_resolves_and_is_cached(key: TestKey) -> None:
    clock = Clock()
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(key.sign(_card())))}
    registry, seen = _registry(routes, {"comms-agent": frozenset({key.kid})}, clock)

    endpoint = await registry.resolve("draft_notice")
    assert endpoint.name == "comms-agent"
    assert endpoint.url == f"{BASE}/"
    assert endpoint.skills == {"draft_notice", "publish_notice"}
    assert await registry.resolve("publish_notice") is endpoint
    assert len(seen) == 2

    clock.now += 61
    await registry.resolve("draft_notice")
    assert len(seen) == 4


@pytest.mark.anyio
async def test_unsigned_card_is_untrusted(key: TestKey) -> None:
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(_card()))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="card is unsigned"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_tampered_card_is_untrusted(key: TestKey) -> None:
    card = key.sign(_card())
    card.description = "tampered after signing"
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(card))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="no valid pinned signature"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_card_signed_by_an_unpinned_key_is_untrusted(key: TestKey) -> None:
    rogue = TestKey()
    routes: Routes = {
        JWKS: _ok(jwks_bytes(key.jwk, rogue.jwk)),
        CARD: _ok(card_bytes(rogue.sign(_card()))),
    }
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="no valid pinned signature"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_jwks_with_only_unpinned_keys_is_untrusted(key: TestKey) -> None:
    rogue = TestKey()
    routes: Routes = {JWKS: _ok(jwks_bytes(rogue.jwk)), CARD: _ok(card_bytes(rogue.sign(_card())))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="JWKS has no pinned key"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_a_pinned_kid_on_another_key_is_ignored(key: TestKey) -> None:
    rogue = TestKey()
    swapped = {**rogue.jwk, "kid": key.kid}  # the JWKS lies about which key carries the kid
    card = rogue.sign(_card())
    routes: Routes = {JWKS: _ok(jwks_bytes(swapped)), CARD: _ok(card_bytes(card))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="JWKS has no pinned key"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_malformed_jwks_entries_are_skipped(key: TestKey) -> None:
    broken = {"kid": key.kid, "kty": "EC"}  # pinned kid, missing coordinates
    routes: Routes = {
        JWKS: _ok(json.dumps({"keys": ["x", broken]}).encode()),
        CARD: _ok(card_bytes(key.sign(_card()))),
    }
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="JWKS has no pinned key"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_card_advertising_an_unexpected_skill_is_untrusted(key: TestKey) -> None:
    card = key.sign(_card(["draft_notice", "open_ticket"]))
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(card))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="not expected"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_card_must_advertise_the_requested_skill(key: TestKey) -> None:
    card = key.sign(_card(["draft_notice"]))
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(card))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="does not advertise publish_notice"):
        await registry.resolve("publish_notice")


@pytest.mark.anyio
async def test_unknown_skill_has_no_agent(key: TestKey) -> None:
    registry, seen = _registry({}, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="no configured agent offers open_ticket"):
        await registry.resolve("open_ticket")
    assert seen == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (lambda: httpx.Response(500), "JWKS returned HTTP 500"),
        (lambda: httpx.Response(200, content=b"{not json"), "JWKS is not strict JSON"),
        (lambda: httpx.Response(200, content=b'{"keys": {}}'), "JWKS has no keys"),
        (lambda: httpx.Response(200, content=b"[]"), "JWKS has no keys"),
        (lambda: httpx.Response(200, content=b" " * (64 * 1024 + 1)), "larger than 65536 B"),
    ],
)
async def test_bad_jwks_responses_fail_closed(
    key: TestKey, response: Callable[[], httpx.Response], reason: str
) -> None:
    routes: Routes = {JWKS: response, CARD: _ok(card_bytes(key.sign(_card())))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match=reason):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_unreachable_jwks_fails_closed(key: TestKey) -> None:
    def refuse() -> httpx.Response:
        raise httpx.ConnectError("refused")

    registry, _ = _registry({JWKS: refuse}, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match="JWKS unreachable"):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_agent_without_pinned_keys_is_untrusted() -> None:
    registry, seen = _registry({}, {})
    with pytest.raises(UntrustedAgentError, match="no pinned keys"):
        await registry.resolve("draft_notice")
    assert seen == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"[]", "not an object"),
        (b'{"name": 3}', "does not parse"),
        (b"{", "not strict JSON"),
    ],
)
async def test_unparseable_cards_are_untrusted(key: TestKey, body: bytes, reason: str) -> None:
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(body)}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match=reason):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "url", "reason"),
    [
        ("ops-agent", f"{BASE}/", "names another agent"),
        ("comms-agent", "http://evil.example:8080/", "configured origin"),
    ],
)
async def test_card_identity_and_interface_are_checked(
    key: TestKey, name: str, url: str, reason: str
) -> None:
    routes: Routes = {
        JWKS: _ok(jwks_bytes(key.jwk)),
        CARD: _ok(card_bytes(key.sign(_card(url=url, name=name)))),
    }
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match=reason):
        await registry.resolve("draft_notice")


@pytest.mark.anyio
async def test_a_legacy_protocol_interface_is_refused(key: TestKey) -> None:
    card = key.sign(build_card("comms-agent", f"{BASE}/", ["draft_notice"], version="0.3"))
    routes: Routes = {JWKS: _ok(jwks_bytes(key.jwk)), CARD: _ok(card_bytes(card))}
    registry, _ = _registry(routes, {"comms-agent": frozenset({key.kid})})
    with pytest.raises(UntrustedAgentError, match=r"A2A 1\.x JSON-RPC"):
        await registry.resolve("draft_notice")


def test_repository_registry_config_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MESH_REGISTRY_FILE", raising=False)
    config = load_registry_config(default_registry_path())
    assert [agent.name for agent in config.agents] == ["comms-agent", "ops-agent"]
    assert config.agents[0].skills == {"draft_notice", "publish_notice"}
    assert config.agents[1].skills == {"propose_ticket", "open_ticket"}


@pytest.mark.parametrize(
    "content",
    [
        "version: 2\ncache_ttl_seconds: 1\nagents: {}\n",
        "version: 1\ncache_ttl_seconds: 1\nagents: {Bad: {}}\n",
        "version: 1\ncache_ttl_seconds: -1\nagents: {}\n",
        "[unclosed\n",
    ],
)
def test_malformed_registry_config_fails_closed(tmp_path: Path, content: str) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(RegistryConfigError):
        load_registry_config(path)


def test_registry_path_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MESH_REGISTRY_FILE", str(tmp_path / "r.yaml"))
    assert default_registry_path() == tmp_path / "r.yaml"


def test_trust_file_round_trip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: TestKey
) -> None:
    path = tmp_path / "trust.json"
    path.write_text(json.dumps({"comms-agent": [key.kid]}), encoding="utf-8")
    monkeypatch.setenv("MESH_TRUST_FILE", str(path))
    assert load_trust() == {"comms-agent": frozenset({key.kid})}


@pytest.mark.parametrize("content", ['{"comms-agent": ["short"]}', '["x"]', "{"])
def test_malformed_trust_file_fails_closed(tmp_path: Path, content: str) -> None:
    path = tmp_path / "trust.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(RegistryConfigError):
        load_trust(path)


def test_missing_trust_file_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MESH_TRUST_FILE", raising=False)
    with pytest.raises(RegistryConfigError, match="MESH_TRUST_FILE"):
        load_trust()
    with pytest.raises(RegistryConfigError, match="cannot read"):
        load_trust(tmp_path / "absent.json")


@pytest.mark.anyio
async def test_card_and_jwks_are_fetched_uncompressed(key: TestKey) -> None:
    headers: list[str] = []
    bomb = gzip.compress(b" " * (1024 * 1024))  # 1 MiB of JSON whitespace in ~1 KiB

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers["Accept-Encoding"])
        return httpx.Response(200, content=bomb, headers={"Content-Encoding": "gzip"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    registry = AgentRegistry(CONFIG, {"comms-agent": frozenset({key.kid})}, http)
    with pytest.raises(UntrustedAgentError, match="content-encoded"):
        await registry.resolve("draft_notice")
    assert headers == ["identity"]


def test_the_agent_of_a_skill_comes_from_the_configuration_alone() -> None:
    registry, seen = _registry({}, {})
    assert registry.agent_for("publish_notice") == "comms-agent"
    with pytest.raises(UntrustedAgentError, match="no configured agent offers open_ticket"):
        registry.agent_for("open_ticket")
    assert seen == []
