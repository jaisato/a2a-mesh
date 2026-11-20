"""`make check` for comms-agent: verify the signed card, then one draft_notice round trip.

Runs on the host against the loopback port of `make up`, with the A2A Python SDK layered on the
project environment (not yet a project dependency, hence the dynamic imports):

    uv run --frozen --with 'a2a-sdk[signing]==1.3.0' python scripts/check-comms.py

1. Fetches the Agent Card and the JWKS, pins the JWKS key to the local key from `make keys` (same
   RFC 7638 thumbprint) and verifies the card signature with the SDK verifier.
2. Sends one draft-notice-input.v1 fixture with the SDK client (which sends A2A-Version: 1.0),
   expects a completed task with one notice-draft.v1 artifact per requested language and
   validates every artifact, its mesh.usage and the task's mesh.usage with the shared contracts.
"""

import argparse
import asyncio
import base64
import hashlib
import importlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from a2a_mesh.contracts import validate

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "contracts/fixtures/draft-notice-input.v1/valid/r2n-ca-es-all-channels.json"


def _module(name: str) -> Any:
    return importlib.import_module(name)


def _thumbprint(jwk: dict[str, str]) -> str:
    members = {name: jwk[name] for name in ("crv", "kty", "x", "y")}
    canonical = json.dumps(members, separators=(",", ":"), sort_keys=True).encode("ascii")
    return base64.urlsafe_b64encode(hashlib.sha256(canonical).digest()).rstrip(b"=").decode()


def _local_jwk(key_path: Path) -> dict[str, str]:
    serialization = _module("cryptography.hazmat.primitives.serialization")
    algorithms = _module("jwt.algorithms")
    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    jwk: dict[str, str] = algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    return jwk


async def _verified_card(url: str, key_path: Path) -> Any:
    httpx = _module("httpx")
    client = _module("a2a.client")
    signing = _module("a2a.utils.signing")
    async with httpx.AsyncClient(timeout=10) as http:
        card = await client.A2ACardResolver(http, url).get_agent_card()
        jwks = (await http.get(f"{url}/.well-known/jwks.json")).raise_for_status().json()
    pinned = _thumbprint(_local_jwk(key_path))
    keys = [key for key in jwks["keys"] if key.get("kid") == pinned == _thumbprint(key)]
    if not keys:
        raise SystemExit(f"the served JWKS does not hold the local key {pinned}")

    def provide(kid: str | None, jku: str | None) -> Any:
        if kid != pinned:
            raise ValueError(f"signature by an unpinned key {kid} (jku {jku})")
        return _module("jwt").PyJWK(keys[0])

    signing.create_signature_verifier(provide, ["ES256"])(card)
    print(f"card signature verifies with a2a-sdk (kid {pinned})")
    return card


async def _round_trip(card: Any, url: str) -> None:
    client_module = _module("a2a.client")
    types = _module("a2a.types")
    json_format = _module("google.protobuf.json_format")
    struct_pb2 = _module("google.protobuf.struct_pb2")
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    # The card names the in-network URL (http://comms-agent:8080); from the host, use the port.
    card.supported_interfaces[0].url = url
    client = await client_module.create_client(
        card, client_config=client_module.ClientConfig(streaming=False)
    )
    message = types.Message(
        role=types.Role.ROLE_USER,
        message_id=str(uuid.uuid4()),
        parts=[types.Part(data=json_format.ParseDict(payload, struct_pb2.Value()))],
    )
    task = None
    async for response in client.send_message(types.SendMessageRequest(message=message)):
        task = response.task
    await client.close()
    if task is None or task.status.state != types.TaskState.TASK_STATE_COMPLETED:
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


async def _main(url: str, key_path: Path) -> None:
    card = await _verified_card(url, key_path)
    await _round_trip(card, url)


def main() -> int:
    parser = argparse.ArgumentParser(description="make check for comms-agent")
    parser.add_argument("--url", default="http://127.0.0.1:18301")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/comms-agent.pem")
    args = parser.parse_args()
    asyncio.run(_main(args.url.rstrip("/"), args.key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
