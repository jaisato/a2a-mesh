"""`make check` for ops-agent: signed card, version gate, propose_ticket, idempotent open_ticket.

Runs on the host against the loopback port of `make up`, in the project environment:

    uv run --frozen python scripts/check-ops.py

1. Fetches the Agent Card and the JWKS, pins the JWKS key to the local key from `make keys` (same
   RFC 7638 thumbprint) and verifies the card signature with the SDK verifier.
2. Sends a request without A2A-Version and expects VersionNotSupportedError (-32009).
3. Sends one propose-ticket-input.v1 fixture with the SDK client (which sends A2A-Version: 1.0) and
   validates the ticket-proposal.v1 artifact and the task's mesh.usage.
4. Mints an approval for that exact proposal with the TEST approver key of `make keys`
   (.local/keys/approver-test.pem, whose public JWKS the agent pins; PR 7 replaces it with the
   console's key), opens the ticket, opens it again with the same request and expects the same
   ticket id, then sends a proposal altered after approval and expects TASK_STATE_REJECTED.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import jwt
from a2a.client import A2ACardResolver, Client, ClientCallContext, ClientConfig, create_client
from a2a.types import AgentCard, Message, Part, Role, SendMessageRequest, Task, TaskState
from google.protobuf import json_format, struct_pb2
from jwt import PyJWK

from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.security import (
    ClientCredentialsTokenSource,
    card_verifier,
    load_private_key,
    public_jwk,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "contracts/fixtures/propose-ticket-input.v1/valid/r2n-signalling-fault.json"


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


def token_source(
    env_file: Path = ROOT / ".env.local", keycloak_url: str | None = None
) -> ClientCredentialsTokenSource:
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
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    base = (keycloak_url or f"http://127.0.0.1:{kc_port}").rstrip("/")
    return ClientCredentialsTokenSource(
        f"{base}/realms/mesh/protocol/openid-connect/token", "diagnosis-worker", secret
    )


async def _verified_card(
    url: str, key_path: Path, tokens: ClientCredentialsTokenSource | None = None
) -> AgentCard:
    bearer = await tokens.token("a2a:propose_ticket") if tokens is not None else None
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    async with httpx.AsyncClient(timeout=10) as http:
        card = await A2ACardResolver(http, url).get_agent_card()
        jwks = (await http.get(f"{url}/.well-known/jwks.json")).raise_for_status().json()
        unversioned = await http.post(
            url,
            json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "x"}},
            headers=headers,
        )
    pinned = public_jwk(load_private_key(key_path))["kid"]  # RFC 7638 thumbprint of the local key
    keys = {key["kid"]: PyJWK(key) for key in jwks["keys"] if key.get("kid") == pinned}
    if not keys or public_jwk(keys[pinned].key)["kid"] != pinned:
        raise SystemExit(f"the served JWKS does not hold the local key {pinned}")
    card_verifier(keys)(card)
    if "oauth2" not in card.security_schemes:
        raise SystemExit("ops-agent card does not declare oauth2 securitySchemes")
    print(f"card signature verifies with a2a-sdk (kid {pinned}, oauth2 declared)")
    if unversioned.json().get("error", {}).get("code") != -32009:
        raise SystemExit(f"a request without A2A-Version was not refused: {unversioned.text}")
    print("request without A2A-Version refused with -32009")
    return card


async def _send(
    client: Client,
    skill: str,
    payload: dict[str, Any],
    tokens: ClientCredentialsTokenSource | None = None,
) -> Task:
    message = Message(
        role=Role.ROLE_USER,
        message_id=str(uuid.uuid4()),
        parts=[Part(data=json_format.ParseDict(payload, struct_pb2.Value()))],
        metadata=json_format.ParseDict({"mesh.skill": skill}, struct_pb2.Struct()),
    )
    call_ctx: ClientCallContext | None = None
    if tokens is not None:
        bearer = await tokens.token(f"a2a:{skill}")
        call_ctx = ClientCallContext(service_parameters={"Authorization": f"Bearer {bearer}"})
    task = None
    async for response in client.send_message(
        SendMessageRequest(message=message), context=call_ctx
    ):
        task = response.task
    if task is None:
        raise SystemExit(f"{skill} returned no task")
    return task


def _artifact(task: Task, skill: str) -> dict[str, Any]:
    if task.status.state != TaskState.TASK_STATE_COMPLETED or len(task.artifacts) != 1:
        raise SystemExit(f"{skill} did not complete with one artifact: {task}")
    usage = json_format.MessageToDict(task.metadata)["mesh.usage"]
    # Protobuf Struct numbers are doubles; usage.v1 counts tokens as integers.
    validate("usage.v1", {**usage, **{k: int(usage[k]) for k in ("input_tokens", "output_tokens")}})
    data: dict[str, Any] = json_format.MessageToDict(task.artifacts[0].parts[0].data)
    return data


def _approval(key_path: Path, proposal: dict[str, Any]) -> str:
    key = load_private_key(key_path)
    now = int(time.time())
    claims = {
        "iss": "https://mesh.jasato.com/console",
        "sub": "make-check",
        "aud": ["ops-agent"],
        "iat": now,
        "exp": now + 300,
        "jti": str(uuid.uuid4()),
        "roles": ["incident-approver"],
        "act": {
            "incident_id": proposal["incident_id"],
            "action_id": proposal["action_id"],
            "skill": "open_ticket",
            "payload_sha256": canonical_sha256(proposal),
        },
    }
    validate("approval-claims.v1", claims)
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": public_jwk(key)["kid"]})


async def _tickets(
    card: AgentCard, url: str, approver: Path, tokens: ClientCredentialsTokenSource
) -> None:
    # The card names the in-network URL (http://ops-agent:8080); from the host, use the port.
    card.supported_interfaces[0].url = url
    client = await create_client(card, client_config=ClientConfig(streaming=False))
    try:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        proposal = _artifact(
            await _send(client, "propose_ticket", payload, tokens), "propose_ticket"
        )
        validate("ticket-proposal.v1", proposal)
        summary = " ".join(proposal[key] for key in ("proposal_id", "category", "priority"))
        print(f"propose_ticket: {summary}")

        request = {
            "action_id": proposal["action_id"],
            "proposal": proposal,
            "approval": _approval(approver, proposal),
        }
        validate("open-ticket-input.v1", request)
        first = _artifact(await _send(client, "open_ticket", request, tokens), "open_ticket")
        again = _artifact(await _send(client, "open_ticket", request, tokens), "open_ticket")
        validate("ticket-ref.v1", first)
        if first != again or first["external_ref"] != proposal["dedupe_key"]:
            raise SystemExit(f"open_ticket is not idempotent: {first} then {again}")
        print(f"open_ticket twice: the same ticket {first['ticket_id']} ({first['port']})")

        altered = {
            **request,
            "proposal": {**proposal, "priority": "P1" if proposal["priority"] != "P1" else "P4"},
        }
        task = await _send(client, "open_ticket", altered, tokens)
        reason = json_format.MessageToDict(task.metadata).get("mesh.reason")
        if task.status.state != TaskState.TASK_STATE_REJECTED or reason != "approval_payload":
            raise SystemExit(f"a proposal altered after approval was not rejected: {task}")
        print("open_ticket with a proposal altered after approval: rejected (approval_payload)")
    finally:
        await client.close()


async def _main(
    url: str, key_path: Path, approver: Path, env_file: Path, keycloak_url: str
) -> None:
    tokens = token_source(env_file, keycloak_url)
    try:
        card = await _verified_card(url, key_path, tokens)
        await _tickets(card, url, approver, tokens)
    finally:
        await tokens.aclose()


def main() -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="make check for ops-agent")
    parser.add_argument("--url", default="http://127.0.0.1:18302")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/ops-agent.pem")
    parser.add_argument("--approver", type=Path, default=ROOT / ".local/keys/approver-test.pem")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    args = parser.parse_args()
    asyncio.run(
        _main(args.url.rstrip("/"), args.key, args.approver, args.env_file, args.keycloak_url)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
