"""`make security-check`: live OAuth2, scope, isolation and Temporal encryption checks.

Runs on the host against the loopback ports of `make up` (honoring ``MESH_KEYCLOAK_PORT`` and
``MESH_CONSOLE_PORT``):

1. Public endpoints remain accessible without a Bearer token, and every Agent Card declares
   ``securitySchemes.oauth2`` (``clientCredentials``) and ``securityRequirements``.
2. Missing Bearer token -> HTTP 401 (RFC 9457 ``application/problem+json`` + ``WWW-Authenticate``)
   on ``diagnosis-agent``, ``comms-agent`` and ``ops-agent``.
3. Forged tokens (``alg: none``, ``HS256``, untrusted ``RS256``) -> HTTP 401 on all three agents.
4. Real Keycloak tokens with the wrong audience -> HTTP 401 on all three agents.
5. Real Keycloak tokens with valid audience but insufficient skill scope -> HTTP 403
   (``insufficient_scope``) on all three agents.
6. Keycloak least-privilege client enforcement: ``mesh-intake`` cannot mint review/publish scopes,
   ``mesh-tools`` cannot mint ``a2a:open_ticket``, and ``mesh-tools`` can mint ``metrics:read``.
7. Cross-caller task isolation on ``diagnosis-agent``: ``mesh-intake`` (``a2a:diagnose_incident``)
   cannot read a task owned by ``console-service``, whereas ``console-service`` with
   ``a2a:review_incident`` can.
8. Temporal payload encryption at rest: inspects raw history events (without codec) and confirms
   stored payloads carry ``encoding=binary/encrypted`` and ``encryption-key-id``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from temporalio.client import Client as TemporalClient

ROOT = Path(__file__).resolve().parent.parent
VERSION = {"A2A-Version": "1.0"}


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def forged_alg_none_token(issuer: str, audience: str, scope: str) -> str:
    now = int(time.time())
    header = _b64u(json.dumps({"alg": "none", "typ": "JWT"}).encode("utf-8"))
    payload = _b64u(
        json.dumps(
            {
                "iss": issuer,
                "sub": "forged-none",
                "aud": audience,
                "scope": scope,
                "iat": now,
                "exp": now + 300,
            }
        ).encode("utf-8")
    )
    return f"{header}.{payload}."


def forged_hs256_token(issuer: str, audience: str, scope: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": issuer,
            "sub": "forged-hs256",
            "aud": audience,
            "scope": scope,
            "iat": now,
            "exp": now + 300,
        },
        "not-a-real-secret-for-security-check-only",
        algorithm="HS256",
        headers={"kid": "forged-hs"},
    )


def forged_untrusted_rs256_token(issuer: str, audience: str, scope: str) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    return jwt.encode(
        {
            "iss": issuer,
            "sub": "forged-rs256",
            "aud": audience,
            "scope": scope,
            "iat": now,
            "exp": now + 300,
        },
        key,
        algorithm="RS256",
        headers={"kid": f"rogue-{uuid.uuid4().hex[:8]}"},
    )


def assert_auth_problem(
    response: httpx.Response,
    *,
    expected_status: int,
    expected_code: str | None = None,
    expect_insufficient_scope: bool = False,
    label: str = "",
) -> None:
    prefix = f"[{label}] " if label else ""
    if response.status_code != expected_status:
        raise ValueError(
            f"{prefix}expected HTTP {expected_status}, got {response.status_code}: "
            f"{response.text[:300]}"
        )
    content_type = response.headers.get("content-type", "")
    if "application/problem+json" not in content_type:
        raise ValueError(f"{prefix}expected application/problem+json, got {content_type!r}")
    www_auth = response.headers.get("www-authenticate", "")
    if "Bearer" not in www_auth:
        raise ValueError(f"{prefix}missing Bearer WWW-Authenticate header: {www_auth!r}")
    if expect_insufficient_scope and "insufficient_scope" not in www_auth:
        raise ValueError(f"{prefix}WWW-Authenticate missing insufficient_scope: {www_auth!r}")
    body = response.json()
    if body.get("status") != expected_status:
        raise ValueError(f"{prefix}problem status mismatch: {body}")
    code = body.get("code")
    if not isinstance(code, str) or not code:
        raise ValueError(f"{prefix}missing fixed error code in problem body: {body}")
    if expected_code is not None and code != expected_code:
        raise ValueError(f"{prefix}expected code {expected_code!r}, got {code!r}")


def assert_card_declares_oauth2(
    card_doc: Mapping[str, Any], expected_scopes: Iterable[str], *, label: str = ""
) -> None:
    prefix = f"[{label}] " if label else ""
    schemes = card_doc.get("securitySchemes")
    if not isinstance(schemes, Mapping) or "oauth2" not in schemes:
        raise ValueError(f"{prefix}card missing securitySchemes.oauth2")
    oauth2 = schemes["oauth2"].get("oauth2SecurityScheme", {})
    cc = oauth2.get("flows", {}).get("clientCredentials", {})
    if not cc.get("tokenUrl"):
        raise ValueError(f"{prefix}card missing clientCredentials.tokenUrl")
    declared = set(cc.get("scopes") or {})
    missing = set(expected_scopes) - declared
    if missing:
        raise ValueError(f"{prefix}card missing scopes {sorted(missing)} (has {sorted(declared)})")
    reqs = card_doc.get("securityRequirements")
    if not isinstance(reqs, list) or not reqs:
        raise ValueError(f"{prefix}card missing securityRequirements")


def verify_encrypted_payloads(events: Iterable[Any]) -> int:
    """Confirm every workflow/activity payload in raw Temporal history is encrypted."""
    encrypted = 0
    for event in events:
        containers: list[Any] = []
        for attr, field in (
            ("workflow_execution_started_event_attributes", "input"),
            ("activity_task_scheduled_event_attributes", "input"),
            ("activity_task_completed_event_attributes", "result"),
            ("workflow_execution_completed_event_attributes", "result"),
        ):
            if event.HasField(attr):
                sub = getattr(event, attr)
                if sub.HasField(field):
                    containers.append(getattr(sub, field))
        for container in containers:
            for payload in container.payloads:
                encoding = payload.metadata.get("encoding", b"")
                key_id = payload.metadata.get("encryption-key-id", b"")
                if encoding != b"binary/encrypted" or not key_id:
                    raise ValueError(
                        f"unencrypted Temporal payload detected (encoding={encoding!r})"
                    )
                encrypted += 1
    return encrypted


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"{path} is missing: run make bootstrap first")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _secret(env: Mapping[str, str], name: str) -> str:
    value = (os.environ.get(name) or env.get(name) or "").strip()
    if not value:
        raise SystemExit(f"{name} missing in .env.local: run make bootstrap")
    return value


def _token_request(
    http: httpx.Client, token_url: str, client_id: str, client_secret: str, scope: str
) -> httpx.Response:
    return http.post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": scope,
        },
    )


def _mint_token(
    http: httpx.Client, token_url: str, client_id: str, client_secret: str, scope: str
) -> str:
    resp = _token_request(http, token_url, client_id, client_secret, scope)
    if resp.status_code != 200:
        raise SystemExit(
            f"Keycloak refused client_credentials for {client_id} scope={scope!r}: "
            f"HTTP {resp.status_code}"
        )
    token = resp.json().get("access_token")
    if not isinstance(token, str) or not token:
        raise SystemExit(f"Keycloak returned empty access_token for {client_id}")
    return token


def _send_message(
    skill: str | None, data: Mapping[str, Any], *, task_id: str | None = None
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "messageId": str(uuid.uuid4()),
        "role": "ROLE_USER",
        "parts": [{"data": dict(data), "mediaType": "application/json"}],
    }
    if skill is not None:
        msg["metadata"] = {"mesh.skill": skill}
    if task_id is not None:
        msg["taskId"] = task_id
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {"message": msg},
    }


def _get_task(task_id: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "GetTask",
        "params": {"id": task_id},
    }


async def _check_temporal_encryption(address: str, *, allow_no_workflows: bool = False) -> str:
    client = await TemporalClient.connect(address)
    async for wf in client.list_workflows(page_size=1):
        history = await client.get_workflow_handle(wf.id, run_id=wf.run_id).fetch_history()
        count = verify_encrypted_payloads(history.events)
        if count == 0:
            raise ValueError(f"workflow {wf.id} history had 0 payloads to inspect")
        return f"Temporal history encrypted ({wf.id}: {count} binary/encrypted payloads)"
    if allow_no_workflows:
        return "Temporal encryption check skipped (--allow-no-workflows: 0 workflows)"
    raise SystemExit(
        "Temporal encryption check found 0 workflows; run make check first or pass "
        "--allow-no-workflows"
    )


def main(argv: list[str] | None = None) -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    console_port = os.environ.get("MESH_CONSOLE_PORT", "18087")
    parser = argparse.ArgumentParser(description="make security-check")
    parser.add_argument("--diagnosis-url", default="http://127.0.0.1:18092")
    parser.add_argument("--comms-url", default="http://127.0.0.1:18301")
    parser.add_argument("--ops-url", default="http://127.0.0.1:18302")
    parser.add_argument("--console-url", default=f"http://127.0.0.1:{console_port}")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    parser.add_argument("--temporal", default="127.0.0.1:18090")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument(
        "--allow-no-workflows",
        action="store_true",
        help="Allow Temporal encryption check to pass when 0 workflows exist yet.",
    )
    args = parser.parse_args(argv)

    env = _read_env_file(args.env_file)
    worker_secret = _secret(env, "KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
    console_svc_secret = _secret(env, "KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
    intake_secret = _secret(env, "KEYCLOAK_INTAKE_CLIENT_SECRET")
    tools_secret = _secret(env, "KEYCLOAK_TOOLS_CLIENT_SECRET")

    issuer = f"{args.keycloak_url.rstrip('/')}/realms/mesh"
    token_url = f"{issuer}/protocol/openid-connect/token"

    agents: list[tuple[str, str, str, str, tuple[str, ...]]] = [
        (
            "diagnosis-agent",
            args.diagnosis_url.rstrip("/"),
            "diagnosis-agent",
            "/healthz",
            ("a2a:diagnose_incident", "a2a:review_incident"),
        ),
        (
            "comms-agent",
            args.comms_url.rstrip("/"),
            "comms-agent",
            "/actuator/health",
            ("a2a:draft_notice", "a2a:publish_notice"),
        ),
        (
            "ops-agent",
            args.ops_url.rstrip("/"),
            "ops-agent",
            "/healthz",
            ("a2a:propose_ticket", "a2a:open_ticket"),
        ),
    ]

    with httpx.Client(timeout=20.0) as http:
        # 1. Public endpoints (no Bearer) + securitySchemes on every Agent Card
        for name, base, _aud, health_path, scopes in agents:
            card_resp = http.get(f"{base}/.well-known/agent-card.json")
            if card_resp.status_code != 200:
                raise SystemExit(f"[{name}] card returned HTTP {card_resp.status_code}")
            assert_card_declares_oauth2(card_resp.json(), scopes, label=name)
            for path in ("/.well-known/jwks.json", health_path):
                pub = http.get(f"{base}{path}")
                if pub.status_code != 200:
                    raise SystemExit(f"[{name}] public {path} returned HTTP {pub.status_code}")
        for label, url in (
            ("comms /public/notices", f"{args.comms_url.rstrip('/')}/public/notices"),
            ("console /avisos", f"{args.console_url.rstrip('/')}/avisos"),
            ("console jwks", f"{args.console_url.rstrip('/')}/.well-known/jwks.json"),
            ("console healthz", f"{args.console_url.rstrip('/')}/healthz"),
        ):
            pub = http.get(url)
            if pub.status_code != 200:
                raise SystemExit(f"[{label}] returned HTTP {pub.status_code}")
        print("1/8 public endpoints OK and all 3 Agent Cards declare OAuth2 securitySchemes")

        # 2. Missing Bearer token -> 401 on all 3 agents (including path-parameter variants)
        probe_body = _get_task("task-does-not-exist")
        for name, base, _aud, _health, _scopes in agents:
            resp = http.post(f"{base}/", json=probe_body, headers=VERSION)
            assert_auth_problem(resp, expected_status=401, label=f"{name} missing bearer")
        comms_param_unauth = http.post(
            f"{args.comms_url.rstrip('/')}/;x=1", json=probe_body, headers=VERSION
        )
        assert_auth_problem(
            comms_param_unauth,
            expected_status=401,
            expected_code="missing_bearer",
            label="comms path-param unauthenticated",
        )
        print("2/8 missing Bearer token refused with 401 RFC 9457 + WWW-Authenticate")

        # 3. Forged tokens (alg:none, HS256, untrusted RS256) -> 401 on all 3 agents
        for name, base, aud, _health, scopes in agents:
            for kind, tok in (
                ("alg:none", forged_alg_none_token(issuer, aud, scopes[0])),
                ("HS256", forged_hs256_token(issuer, aud, scopes[0])),
                ("untrusted RS256", forged_untrusted_rs256_token(issuer, aud, scopes[0])),
            ):
                resp = http.post(
                    f"{base}/",
                    json=probe_body,
                    headers={**VERSION, "Authorization": f"Bearer {tok}"},
                )
                assert_auth_problem(resp, expected_status=401, label=f"{name} {kind}")
        print("3/8 forged tokens (alg:none, HS256, untrusted RS256) refused with 401")

        # Mint real Keycloak tokens for each service client
        tok_draft = _mint_token(
            http, token_url, "diagnosis-worker", worker_secret, "a2a:draft_notice"
        )
        tok_publish = _mint_token(
            http, token_url, "diagnosis-worker", worker_secret, "a2a:publish_notice"
        )
        tok_propose = _mint_token(
            http, token_url, "diagnosis-worker", worker_secret, "a2a:propose_ticket"
        )
        tok_console_diag = _mint_token(
            http, token_url, "console-service", console_svc_secret, "a2a:diagnose_incident"
        )
        tok_console_review = _mint_token(
            http, token_url, "console-service", console_svc_secret, "a2a:review_incident"
        )
        tok_intake_diag = _mint_token(
            http, token_url, "mesh-intake", intake_secret, "a2a:diagnose_incident"
        )
        tok_tools_metrics = _mint_token(http, token_url, "mesh-tools", tools_secret, "metrics:read")

        # 4. Wrong audience -> 401 across all 3 agents
        wrong_aud_cases = [
            ("comms-agent <- ops token", args.comms_url.rstrip("/"), tok_propose),
            ("comms-agent <- diagnosis token", args.comms_url.rstrip("/"), tok_console_diag),
            ("ops-agent <- comms token", args.ops_url.rstrip("/"), tok_draft),
            ("ops-agent <- diagnosis token", args.ops_url.rstrip("/"), tok_console_diag),
            ("diagnosis-agent <- comms token", args.diagnosis_url.rstrip("/"), tok_draft),
            ("diagnosis-agent <- ops token", args.diagnosis_url.rstrip("/"), tok_propose),
        ]
        for label, base, tok in wrong_aud_cases:
            resp = http.post(
                f"{base}/",
                json=probe_body,
                headers={**VERSION, "Authorization": f"Bearer {tok}"},
            )
            assert_auth_problem(
                resp, expected_status=401, expected_code="invalid_audience", label=label
            )
        print("4/8 wrong-audience tokens refused with 401 (invalid_audience) across all 3 agents")

        # 5. Wrong skill scope & parser/routing bypass probes across all 3 agents
        comms_pub = http.post(
            f"{args.comms_url.rstrip('/')}/",
            json=_send_message("publish_notice", {"action_id": "act-1"}),
            headers={**VERSION, "Authorization": f"Bearer {tok_draft}"},
        )
        assert_auth_problem(
            comms_pub,
            expected_status=403,
            expected_code="insufficient_scope",
            expect_insufficient_scope=True,
            label="comms draft token -> publish_notice",
        )
        comms_omitted_skill = http.post(
            f"{args.comms_url.rstrip('/')}/",
            json=_send_message(None, {"incident": {"incident_id": "x"}}),
            headers={**VERSION, "Authorization": f"Bearer {tok_publish}"},
        )
        assert_auth_problem(
            comms_omitted_skill,
            expected_status=403,
            expected_code="insufficient_scope",
            expect_insufficient_scope=True,
            label="comms publish token -> omitted mesh.skill",
        )
        comms_comment = http.post(
            f"{args.comms_url.rstrip('/')}/",
            content=b"/* bypass */"
            + json.dumps(_send_message("publish_notice", {"action_id": "act-1"})).encode("utf-8"),
            headers={
                **VERSION,
                "Content-Type": "application/json",
                "Authorization": f"Bearer {tok_draft}",
            },
        )
        if comms_comment.status_code != 400:
            raise SystemExit(
                f"[comms lenient-JSON bypass] expected HTTP 400, got {comms_comment.status_code}"
            )
        ops_open = http.post(
            f"{args.ops_url.rstrip('/')}/",
            json=_send_message("open_ticket", {"action_id": "act-1"}),
            headers={**VERSION, "Authorization": f"Bearer {tok_propose}"},
        )
        assert_auth_problem(
            ops_open,
            expected_status=403,
            expected_code="insufficient_scope",
            expect_insufficient_scope=True,
            label="ops propose token -> open_ticket",
        )
        diag_review = http.post(
            f"{args.diagnosis_url.rstrip('/')}/",
            json=_send_message(
                "diagnose_incident",
                {"review_id": "rev-1", "decisions": []},
                task_id="task-any",
            ),
            headers={**VERSION, "Authorization": f"Bearer {tok_intake_diag}"},
        )
        assert_auth_problem(
            diag_review,
            expected_status=403,
            expected_code="insufficient_scope",
            expect_insufficient_scope=True,
            label="diagnosis diagnose token -> review submission",
        )
        diag_review_no_task = http.post(
            f"{args.diagnosis_url.rstrip('/')}/",
            json=_send_message("diagnose_incident", {"review_id": "rev-1"}),
            headers={**VERSION, "Authorization": f"Bearer {tok_console_review}"},
        )
        assert_auth_problem(
            diag_review_no_task,
            expected_status=403,
            expected_code="insufficient_scope",
            expect_insufficient_scope=True,
            label="diagnosis review token -> SendMessage without taskId",
        )
        print("5/8 insufficient skill scopes & bypass probes refused on all 3 agents")

        # 6. Keycloak least-privilege client boundaries
        for cid, secret, forbidden_scope in (
            ("mesh-intake", intake_secret, "a2a:review_incident"),
            ("mesh-intake", intake_secret, "a2a:publish_notice"),
            ("mesh-tools", tools_secret, "a2a:open_ticket"),
            ("console-service", console_svc_secret, "a2a:publish_notice"),
        ):
            refused = _token_request(http, token_url, cid, secret, forbidden_scope)
            if refused.status_code != 400 or refused.json().get("error") != "invalid_scope":
                raise SystemExit(
                    f"Keycloak did not refuse {cid} requesting {forbidden_scope}: "
                    f"HTTP {refused.status_code} {refused.text[:200]}"
                )
        metrics_claims = jwt.decode(tok_tools_metrics, options={"verify_signature": False})
        if "metrics:read" not in str(metrics_claims.get("scope", "")).split():
            raise SystemExit("mesh-tools token missing metrics:read scope")
        print("6/8 Keycloak least-privilege client scopes enforced (invalid_scope + metrics:read)")

        # 7. Cross-caller task isolation on diagnosis-agent
        # An invalid-contract SendMessage persists a rejected task owned by console-service without
        # triggering Temporal or an LLM call.
        diag_base = args.diagnosis_url.rstrip("/")
        created = (
            http.post(
                f"{diag_base}/",
                json=_send_message("diagnose_incident", {"invalid": True}),
                headers={**VERSION, "Authorization": f"Bearer {tok_console_diag}"},
            )
            .raise_for_status()
            .json()
        )
        task_id = created["result"]["task"]["id"]

        own_read = (
            http.post(
                f"{diag_base}/",
                json=_get_task(task_id),
                headers={**VERSION, "Authorization": f"Bearer {tok_console_diag}"},
            )
            .raise_for_status()
            .json()
        )
        if own_read.get("result", {}).get("id") != task_id:
            raise SystemExit(f"owner could not read own task {task_id}")

        cross_read = (
            http.post(
                f"{diag_base}/",
                json=_get_task(task_id),
                headers={**VERSION, "Authorization": f"Bearer {tok_intake_diag}"},
            )
            .raise_for_status()
            .json()
        )
        if cross_read.get("error", {}).get("code") != -32001:
            raise SystemExit(
                f"cross-caller GetTask was not isolated with -32001: {json.dumps(cross_read)[:200]}"
            )

        reviewer_read = (
            http.post(
                f"{diag_base}/",
                json=_get_task(task_id),
                headers={**VERSION, "Authorization": f"Bearer {tok_console_review}"},
            )
            .raise_for_status()
            .json()
        )
        if reviewer_read.get("result", {}).get("id") != task_id:
            raise SystemExit(f"reviewer could not read task {task_id}")
        print(f"7/8 cross-caller task isolation OK ({task_id}: intake -32001, reviewer 200)")

    # 8. Temporal payload encryption at rest
    enc_summary = asyncio.run(
        _check_temporal_encryption(args.temporal, allow_no_workflows=args.allow_no_workflows)
    )
    print(f"8/8 {enc_summary}")
    print("security-check OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
