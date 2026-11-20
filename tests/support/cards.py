"""Agent Cards for tests, signed with keys generated per test run (never committed)."""

import json

from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill

from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk, sign_card


def build_card(name: str, url: str, skills: list[str], *, version: str = "1.0") -> AgentCard:
    return AgentCard(
        name=name,
        description=f"{name} test double",
        version="0.1.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version=version)
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[
            AgentSkill(id=skill, name=skill, description=skill, tags=["test"]) for skill in skills
        ],
    )


class TestKey:
    """A fresh P-256 key with its public JWK."""

    __test__ = False  # not a pytest class

    def __init__(self) -> None:
        self.pem = generate_private_key_pem()
        self.jwk = public_jwk(private_key_from_pem(self.pem))
        self.kid = self.jwk["kid"]

    def sign(self, card: AgentCard, jku: str = "http://agent/.well-known/jwks.json") -> AgentCard:
        return sign_card(card, self.pem, jku)


def card_bytes(card: AgentCard) -> bytes:
    return json.dumps(agent_card_to_dict(card)).encode("utf-8")


def jwks_bytes(*jwks: dict[str, str]) -> bytes:
    return json.dumps({"keys": list(jwks)}).encode("utf-8")
