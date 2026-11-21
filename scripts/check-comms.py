"""`make check` for comms-agent: verify the signed card, then one draft_notice round trip.

Runs on the host against the loopback port of `make up`, in the project environment:

    uv run --frozen python scripts/check-comms.py

1. Fetches the Agent Card and the JWKS, pins the JWKS key to the local key from `make keys` (same
   RFC 7638 thumbprint) and verifies the card signature with the SDK verifier.
2. Sends one draft-notice-input.v1 fixture with the SDK client (which sends A2A-Version: 1.0),
   expects a completed task with one notice-draft.v1 artifact per requested language and
   validates every artifact, its mesh.usage and the task's mesh.usage with the shared contracts.
"""

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from a2a.client import A2ACardResolver, ClientCallContext, ClientConfig, create_client
from a2a.types import AgentCard, Message, Part, Role, SendMessageRequest, TaskState
from google.protobuf import json_format, struct_pb2
from jwt import PyJWK

from a2a_mesh.contracts import validate
from a2a_mesh.security import (
    ClientCredentialsTokenSource,
    card_verifier,
    load_private_key,
    public_jwk,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "contracts/fixtures/draft-notice-input.v1/valid/r2n-ca-es-all-channels.json"


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _token_source(env_file: Path, keycloak_url: str) -> ClientCredentialsTokenSource:
    values = _read_env_file(env_file)
    secret = (
        os.environ.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
        or values.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
        or ""
    ).strip()
    if not secret:
        raise SystemExit(
            f"KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET missing in {env_file}: run make bootstrap"
        )
    token_url = f"{keycloak_url.rstrip('/')}/realms/mesh/protocol/openid-connect/token"
    return ClientCredentialsTokenSource(token_url, "diagnosis-worker", secret)


async def _verified_card(url: str, key_path: Path) -> AgentCard:
    async with httpx.AsyncClient(timeout=10) as http:
        card = await A2ACardResolver(http, url).get_agent_card()
        jwks = (await http.get(f"{url}/.well-known/jwks.json")).raise_for_status().json()
    pinned = public_jwk(load_private_key(key_path))["kid"]  # RFC 7638 thumbprint of the local key
    keys = {key["kid"]: PyJWK(key) for key in jwks["keys"] if key.get("kid") == pinned}
    if not keys or public_jwk(keys[pinned].key)["kid"] != pinned:
        raise SystemExit(f"the served JWKS does not hold the local key {pinned}")
    card_verifier(keys)(card)
    if "oauth2" not in card.security_schemes:
        raise SystemExit("comms-agent card does not declare oauth2 securitySchemes")
    print(f"card signature verifies with a2a-sdk (kid {pinned}, oauth2 declared)")
    return card


async def _round_trip(card: AgentCard, url: str, tokens: ClientCredentialsTokenSource) -> None:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    # The card names the in-network URL (http://comms-agent:8080); from the host, use the port.
    card.supported_interfaces[0].url = url
    bearer = await tokens.token("a2a:draft_notice")
    call_ctx = ClientCallContext(service_parameters={"Authorization": f"Bearer {bearer}"})
    client = await create_client(card, client_config=ClientConfig(streaming=False))
    message = Message(
        role=Role.ROLE_USER,
        message_id=str(uuid.uuid4()),
        parts=[Part(data=json_format.ParseDict(payload, struct_pb2.Value()))],
    )
    task = None
    try:
        async for response in client.send_message(
            SendMessageRequest(message=message), context=call_ctx
        ):
            task = response.task
    finally:
        await client.close()
    if task is None or task.status.state != TaskState.TASK_STATE_COMPLETED:
        raise SystemExit(f"draft_notice did not complete: {task}")
    languages = []
    for artifact in task.artifacts:
        draft = json_format.MessageToDict(artifact.parts[0].data)
        validate("notice-draft.v1", draft)
        _validate_usage(json_format.MessageToDict(artifact.metadata)["mesh.usage"])
        languages.append(draft["language"])
    _validate_usage(json_format.MessageToDict(task.metadata)["mesh.usage"])
    if languages != payload["languages"]:
        raise SystemExit(f"expected drafts in {payload['languages']}, got {languages}")
    print(f"draft_notice completed task {task.id}: notice-draft.v1 drafts in {languages}")


def _validate_usage(usage: dict[str, Any]) -> None:
    # Protobuf Struct numbers are doubles; usage.v1 counts tokens as integers.
    tokens = {name: int(usage[name]) for name in ("input_tokens", "output_tokens")}
    validate("usage.v1", {**usage, **tokens})


async def _main(url: str, key_path: Path, env_file: Path, keycloak_url: str) -> None:
    tokens = _token_source(env_file, keycloak_url)
    try:
        card = await _verified_card(url, key_path)
        await _round_trip(card, url, tokens)
    finally:
        await tokens.aclose()


def main() -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="make check for comms-agent")
    parser.add_argument("--url", default="http://127.0.0.1:18301")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/comms-agent.pem")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    args = parser.parse_args()
    asyncio.run(_main(args.url.rstrip("/"), args.key, args.env_file, args.keycloak_url))
    return 0


if __name__ == "__main__":
    sys.exit(main())
