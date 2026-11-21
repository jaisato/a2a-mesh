"""ConsoleSettings fails closed on missing secrets, HTTP in production and unsafe OIDC algs."""

from pathlib import Path

import pytest

from a2a_mesh.console.settings import ConsoleSettings
from a2a_mesh.security import ProductionGuardError


def _valid_prod() -> dict[str, str]:
    return {
        "MESH_CONSOLE_PUBLIC_URL": "https://mesh.jasato.com",
        "MESH_OIDC_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
        "MESH_OIDC_INTERNAL_URL": "http://keycloak:8080/realms/mesh",
        "MESH_OIDC_CLIENT_SECRET": "client-secret",
        "MESH_CONSOLE_SERVICE_CLIENT_SECRET": "console-service-secret",
        "MESH_APPROVAL_SIGNING_KEY_PATH": "/run/secrets/console_approval_signing_key",
        "MESH_CONSOLE_DB_PASSWORD": "db-password",
    }


def test_production_settings_parse_and_enable_secure_cookies() -> None:
    settings = ConsoleSettings.from_env(_valid_prod())
    assert settings.environment == "production"
    assert settings.secure_cookies is True
    assert settings.oidc_issuer == "https://auth.mesh.jasato.com/realms/mesh"
    assert settings.oidc_internal_url == "http://keycloak:8080/realms/mesh"
    assert settings.oidc_allowed_algs == ("RS256",)
    assert settings.approval_issuer == "mesh-console"
    assert settings.approval_ttl_seconds == 600


def test_http_urls_are_refused_in_production_and_allowed_in_local() -> None:
    env = {
        **_valid_prod(),
        "MESH_CONSOLE_PUBLIC_URL": "http://127.0.0.1:18087",
        "MESH_OIDC_ISSUER": "http://127.0.0.1:18089/realms/mesh",
    }
    with pytest.raises(ProductionGuardError, match="plain HTTP"):
        ConsoleSettings.from_env(env)
    local = ConsoleSettings.from_env({**env, "MESH_ENV": "local"})
    assert local.secure_cookies is False
    assert local.public_url == "http://127.0.0.1:18087"


@pytest.mark.parametrize(
    ("missing", "match"),
    [
        ("MESH_CONSOLE_PUBLIC_URL", "MESH_CONSOLE_PUBLIC_URL is required"),
        ("MESH_OIDC_ISSUER", "MESH_OIDC_ISSUER is required"),
        ("MESH_OIDC_CLIENT_SECRET", "MESH_OIDC_CLIENT_SECRET is required"),
        ("MESH_CONSOLE_SERVICE_CLIENT_SECRET", "MESH_CONSOLE_SERVICE_CLIENT_SECRET is required"),
        ("MESH_APPROVAL_SIGNING_KEY_PATH", "MESH_APPROVAL_SIGNING_KEY_PATH is required"),
        ("MESH_CONSOLE_DB_PASSWORD", "MESH_CONSOLE_DB_PASSWORD is required"),
    ],
)
def test_required_settings_fail_closed(missing: str, match: str) -> None:
    env = _valid_prod()
    del env[missing]
    with pytest.raises(ValueError, match=match):
        ConsoleSettings.from_env(env)


def test_invalid_urls_algs_and_bounds_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        ConsoleSettings.from_env({**_valid_prod(), "MESH_CONSOLE_PUBLIC_URL": "ftp://x"})
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        ConsoleSettings.from_env({**_valid_prod(), "MESH_OIDC_ISSUER": "https://a/b?q=1"})
    for bad_alg in ("none", "HS256", "RS256,HS256", ""):
        with pytest.raises(ValueError, match="MESH_OIDC_ALLOWED_ALGS"):
            ConsoleSettings.from_env({**_valid_prod(), "MESH_OIDC_ALLOWED_ALGS": bad_alg})
    with pytest.raises(ValueError, match="must be an integer"):
        ConsoleSettings.from_env({**_valid_prod(), "PORT": "abc"})
    with pytest.raises(ValueError, match="between 180 and 600"):
        ConsoleSettings.from_env({**_valid_prod(), "MESH_APPROVAL_TTL_SECONDS": "900"})
    with pytest.raises(ValueError, match="between 1800 and 86400"):
        ConsoleSettings.from_env({**_valid_prod(), "MESH_SESSION_ABSOLUTE_SECONDS": "600"})

    sqlite_env = _valid_prod()
    del sqlite_env["MESH_CONSOLE_DB_PASSWORD"]
    sqlite_env["MESH_CONSOLE_DB_URL"] = f"sqlite+aiosqlite:///{tmp_path}/c.db"
    sqlite_env["MESH_SCENARIOS_DIR"] = str(tmp_path)
    loaded = ConsoleSettings.from_env(sqlite_env)
    assert loaded.scenarios_dir == tmp_path


@pytest.mark.anyio
async def test_diagnosis_client_requests_per_operation_scopes_and_handles_token_errors() -> None:
    import json
    from urllib.parse import parse_qs

    import httpx

    from a2a_mesh.console.clients import DiagnosisClient, DiagnosisError
    from a2a_mesh.security import ClientCredentialsTokenSource

    token_scopes: list[str] = []
    rpc_auth: list[tuple[str, str]] = []

    def token_handler(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        scope = form["scope"]
        token_scopes.append(scope)
        return httpx.Response(
            200, json={"access_token": f"tok-{scope.replace(':', '_')}", "expires_in": 300}
        )

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        rpc_auth.append((method, request.headers.get("authorization", "")))
        if method == "ListTasks":
            result: object = {"tasks": [], "totalSize": 0, "pageSize": 20}
        elif method == "GetTask":
            result = {"id": "t-1", "contextId": "c-1", "status": {"state": "TASK_STATE_WORKING"}}
        else:
            result = {
                "task": {"id": "t-1", "contextId": "c-1", "status": {"state": "TASK_STATE_WORKING"}}
            }
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    source = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "console-service",
        "console-svc-secret",
        transport=httpx.MockTransport(token_handler),
    )
    client = DiagnosisClient(
        "http://diagnosis-agent:8080",
        token_source=source,
        transport=httpx.MockTransport(rpc_handler),
    )
    try:
        await client.list_tasks()
        await client.get_task("t-1")
        await client.submit_incident(
            {
                "incident_id": "R1-test",
                "source": "renfe-gtfs-rt",
                "detected_at": "2026-11-21T10:00:00Z",
                "lines": ["R1"],
                "cause": "TECHNICAL_PROBLEM",
                "effect": "SIGNIFICANT_DELAYS",
                "severity": "WARNING",
                "description": {"ca": "Incidència a la R1."},
            },
            requested_by="approver",
        )
        await client.submit_review(
            "t-1",
            "c-1",
            {
                "review_id": "rev-1",
                "decisions": [
                    {"review": {"action_id": "act-1", "decision": "reject", "comment": "duplicate"}}
                ],
            },
        )
        assert rpc_auth == [
            ("ListTasks", "Bearer tok-a2a_review_incident"),
            ("GetTask", "Bearer tok-a2a_review_incident"),
            ("SendMessage", "Bearer tok-a2a_diagnose_incident"),
            ("SendMessage", "Bearer tok-a2a_review_incident"),
        ]
        assert sorted(set(token_scopes)) == ["a2a:diagnose_incident", "a2a:review_incident"]
    finally:
        await client.aclose()

    broken_source = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "console-service",
        "console-svc-secret",
        transport=httpx.MockTransport(lambda _: httpx.Response(503, text="down")),
    )
    broken_client = DiagnosisClient(
        "http://diagnosis-agent:8080",
        token_source=broken_source,
        transport=httpx.MockTransport(rpc_handler),
    )
    try:
        with pytest.raises(DiagnosisError, match="token unavailable"):
            await broken_client.list_tasks()
    finally:
        await broken_client.aclose()
