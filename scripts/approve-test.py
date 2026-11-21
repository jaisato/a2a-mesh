"""The scripted approver of `make check` until the console (PR 7b): TEST approvals only.

Mints approval tokens (approval-claims.v1, ES256) with the TEST approver key of `make keys`
(.local/keys/approver-test.pem, marked ``mesh_test_only``: the agents accept its JWKS only with
MESH_ENV=local or test), exactly as the console will after the human's login: one token per
action of a ``review-request.v1``, for its agent (``aud``), skill, action, incident and the JCS
SHA-256 of the exact payload (the edited one for an edit), valid for 10 minutes. It sends
``review-submission.v1`` to diagnosis-agent as a SendMessage that continues the task waiting in
``input-required``. scripts/check-diagnosis.py drives it for the five scenarios; by hand:

    uv run --frozen python scripts/approve-test.py --task <task id> [--reject]

approves (or rejects) every pending action of that task once.
"""

import argparse
import os
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import jwt

from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.security import load_private_key, public_jwk

ROOT = Path(__file__).resolve().parent.parent
KEY = ROOT / ".local/keys/approver-test.pem"
VERSION = {"A2A-Version": "1.0"}
LIFETIME = 600  # seconds; the agents accept at most 900


class Approver:
    """The TEST approver key and what it signs."""

    def __init__(self, key_path: Path = KEY) -> None:
        self.key = load_private_key(key_path)
        self.kid = public_jwk(self.key)["kid"]

    def approve(
        self,
        review: Mapping[str, Any],
        action: Mapping[str, Any],
        payload: Mapping[str, Any] | None = None,
        **changes: Any,
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": "https://mesh.jasato.com/console",
            "sub": "approver-test",
            "aud": [action["agent"]],
            "iat": now - 5,
            "exp": now + LIFETIME,
            "jti": str(uuid.uuid4()),
            "roles": ["incident-approver"],
            "act": {
                "incident_id": review["incident_id"],
                "action_id": action["action_id"],
                "skill": action["skill"],
                "payload_sha256": canonical_sha256(
                    action["payload"] if payload is None else payload
                ),
            },
            **changes,
        }
        validate("approval-claims.v1", claims)
        return jwt.encode(claims, self.key, algorithm="ES256", headers={"kid": self.kid})


def review_of(task: Mapping[str, Any]) -> dict[str, Any]:
    """The ``review-request.v1`` of a task waiting in ``input-required``."""
    if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
        raise SystemExit(f"task {task['id']} is {task['status']['state']}, not input-required")
    (artifact,) = [
        a for a in task["artifacts"] if a["metadata"]["mesh.contract"] == "review-request.v1"
    ]
    review: dict[str, Any] = artifact["parts"][0]["data"]
    validate("review-request.v1", review)
    return review


def decide(
    approver: Approver, review: Mapping[str, Any], decisions: Mapping[str, tuple[str, Any]]
) -> tuple[dict[str, Any], dict[str, tuple[str, Any]]]:
    """A submission for ``decisions`` (action id -> (approve|edit|reject, edited payload or None)).

    Also returns, per approved or edited action, the token and the exact payload it signs.
    """
    actions = {action["action_id"]: action for action in review["actions"]}
    items, signed = [], {}
    for action_id, (decision, edited) in decisions.items():
        action = actions[action_id]
        item: dict[str, Any] = {"review": {"action_id": action_id, "decision": decision}}
        if decision == "edit":
            item["review"]["edited_payload"] = edited
        if decision != "reject":
            payload = edited if decision == "edit" else action["payload"]
            item["approval"] = approver.approve(review, action, payload)
            signed[action_id] = (item["approval"], payload)
        items.append(item)
    submission = {"review_id": review["review_id"], "decisions": items}
    validate("review-submission.v1", submission)
    return submission, signed


def _review_token(env_file: Path, keycloak_url: str) -> str:
    values: dict[str, str] = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    secret = (
        os.environ.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or values.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or ""
    ).strip()
    if not secret:
        raise SystemExit(
            f"KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET missing in {env_file}: run make bootstrap"
        )
    resp = httpx.post(
        f"{keycloak_url.rstrip('/')}/realms/mesh/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "console-service",
            "client_secret": secret,
            "scope": "a2a:review_incident",
        },
        timeout=15.0,
    ).raise_for_status()
    return str(resp.json()["access_token"])


def submit(
    http: httpx.Client,
    task: Mapping[str, Any],
    submission: Mapping[str, Any],
    *,
    bearer_token: str | None = None,
) -> Any:
    """SendMessage continuing ``task``; the JSON-RPC response (``result`` or ``error``)."""
    message = {
        "messageId": str(uuid.uuid4()),
        "taskId": task["id"],
        "contextId": task["contextId"],
        "role": "ROLE_USER",
        "parts": [{"data": submission, "mediaType": "application/json"}],
        "metadata": {"mesh.skill": "diagnose_incident"},
    }
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {"message": message},
    }
    headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else None
    return http.post("/", json=body, headers=headers).raise_for_status().json()


def main() -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="approve (or reject) a task's pending review")
    parser.add_argument("--url", default="http://127.0.0.1:18092")
    parser.add_argument("--task", required=True)
    parser.add_argument("--reject", action="store_true")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    args = parser.parse_args()
    token = _review_token(args.env_file, args.keycloak_url)
    headers = {**VERSION, "Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=args.url, headers=headers, timeout=60) as http:
        body = {"jsonrpc": "2.0", "id": "1", "method": "GetTask", "params": {"id": args.task}}
        task = http.post("/", json=body).raise_for_status().json()["result"]
        review = review_of(task)
        decision = "reject" if args.reject else "approve"
        submission, _ = decide(
            Approver(), review, {a["action_id"]: (decision, None) for a in review["actions"]}
        )
        answer = submit(http, task, submission)
    if "error" in answer:
        print(f"refused: {answer['error']['message']}")
        return 1
    print(f"{decision}d {len(review['actions'])} actions of review {review['review_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
