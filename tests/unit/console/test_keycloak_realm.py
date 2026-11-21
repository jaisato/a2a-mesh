"""Security invariants of the committed Keycloak realm, entrypoint script and E2E form parser."""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
REALM_PATH = ROOT / "docker" / "keycloak" / "realm-mesh.json"
ENTRYPOINT_PATH = ROOT / "docker" / "keycloak" / "entrypoint.sh"

_EXPECTED_SERVICE_CLIENTS: dict[str, tuple[str, list[str]]] = {
    "diagnosis-worker": (
        "${KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET}",
        ["a2a:draft_notice", "a2a:publish_notice", "a2a:propose_ticket", "a2a:open_ticket"],
    ),
    "console-service": (
        "${KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET}",
        ["a2a:diagnose_incident", "a2a:review_incident"],
    ),
    "mesh-intake": (
        "${KEYCLOAK_INTAKE_CLIENT_SECRET}",
        ["a2a:diagnose_incident"],
    ),
    "mesh-tools": (
        "${KEYCLOAK_TOOLS_CLIENT_SECRET}",
        ["metrics:read"],
    ),
}

_EXPECTED_SCOPE_AUDIENCES: dict[str, str | None] = {
    "a2a:draft_notice": "comms-agent",
    "a2a:publish_notice": "comms-agent",
    "a2a:propose_ticket": "ops-agent",
    "a2a:open_ticket": "ops-agent",
    "a2a:diagnose_incident": "diagnosis-agent",
    "a2a:review_incident": "diagnosis-agent",
    "metrics:read": None,
}


def test_realm_mesh_json_has_no_users_no_hardcoded_secrets_and_enforces_pkce() -> None:
    realm = json.loads(REALM_PATH.read_text(encoding="utf-8"))
    assert realm["realm"] == "mesh"
    assert realm["enabled"] is True
    assert "users" not in realm
    assert realm["registrationAllowed"] is False
    assert realm["bruteForceProtected"] is True
    assert realm["defaultSignatureAlgorithm"] == "RS256"
    assert 60 <= realm["accessTokenLifespan"] <= 600
    assert realm["attributes"]["CreateDefaultClientScopes"] == "true"

    role_names = {r["name"] for r in realm["roles"]["realm"]}
    assert role_names == {"incident-approver", "incident-viewer"}

    (client,) = [c for c in realm["clients"] if c["clientId"] == "console"]
    assert client["publicClient"] is False
    assert client["secret"] == "${KEYCLOAK_CONSOLE_CLIENT_SECRET}"
    assert client["standardFlowEnabled"] is True
    assert client["implicitFlowEnabled"] is False
    assert client["directAccessGrantsEnabled"] is False
    assert client["serviceAccountsEnabled"] is False
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["redirectUris"] == ["${MESH_CONSOLE_PUBLIC_URL}/auth/callback"]
    assert client["webOrigins"] == ["${MESH_CONSOLE_PUBLIC_URL}"]


def test_realm_mesh_json_defines_per_skill_scopes_and_least_privilege_service_clients() -> None:
    realm = json.loads(REALM_PATH.read_text(encoding="utf-8"))

    scopes = {s["name"]: s for s in realm["clientScopes"]}
    assert set(scopes) == set(_EXPECTED_SCOPE_AUDIENCES)
    for name, audience in _EXPECTED_SCOPE_AUDIENCES.items():
        scope = scopes[name]
        assert scope["protocol"] == "openid-connect"
        assert scope["attributes"]["include.in.token.scope"] == "true"
        mappers = scope.get("protocolMappers", [])
        if audience is None:
            assert mappers == []
        else:
            (aud_mapper,) = [m for m in mappers if m["protocolMapper"] == "oidc-audience-mapper"]
            assert aud_mapper["config"]["included.custom.audience"] == audience
            assert aud_mapper["config"]["access.token.claim"] == "true"
            assert aud_mapper["config"]["id.token.claim"] == "false"

    clients = {c["clientId"]: c for c in realm["clients"]}
    for client_id, (secret_placeholder, expected_scopes) in _EXPECTED_SERVICE_CLIENTS.items():
        client = clients[client_id]
        assert client["publicClient"] is False
        assert client["secret"] == secret_placeholder
        assert client["standardFlowEnabled"] is False
        assert client["implicitFlowEnabled"] is False
        assert client["directAccessGrantsEnabled"] is False
        assert client["serviceAccountsEnabled"] is True
        assert client["fullScopeAllowed"] is False
        assert client["defaultClientScopes"] == []
        assert client["optionalClientScopes"] == expected_scopes
        assert client["attributes"]["access.token.signed.response.alg"] == "RS256"
        assert client["attributes"]["use.refresh.tokens"] == "false"
        sub_mappers = [
            m for m in client.get("protocolMappers", []) if m["protocolMapper"] == "oidc-sub-mapper"
        ]
        assert len(sub_mappers) == 1
        assert sub_mappers[0]["config"]["access.token.claim"] == "true"


def test_keycloak_entrypoint_renders_template_validates_and_unsets_secrets(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    fake_kc = tmp_path / "kc.sh"
    fake_kc.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*"\n'
        'env | grep -E "^KEYCLOAK_.*_CLIENT_SECRET=" || true\n',
        encoding="utf-8",
    )
    fake_kc.chmod(0o755)
    import_dir = tmp_path / "import"

    env = {
        **os.environ,
        "KEYCLOAK_CONSOLE_CLIENT_SECRET": "a1b2c3d4e5f6",
        "KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET": "worker-secret-01",
        "KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET": "console-svc-secret-02",
        "KEYCLOAK_INTAKE_CLIENT_SECRET": "intake-secret-03",
        "KEYCLOAK_TOOLS_CLIENT_SECRET": "tools-secret-04",
        "MESH_CONSOLE_PUBLIC_URL": "http://127.0.0.1:18087/",
        "MESH_REALM_TEMPLATE": str(REALM_PATH),
        "MESH_REALM_IMPORT_DIR": str(import_dir),
        "MESH_KC_BIN": str(fake_kc),
    }
    ok = subprocess.run(
        [bash, str(ENTRYPOINT_PATH), "start", "--optimized", "--import-realm"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    # Only the args line is printed; all 5 client secret env vars must be unset before exec.
    assert ok.stdout.strip() == "start --optimized --import-realm"

    rendered = json.loads((import_dir / "realm-mesh.json").read_text(encoding="utf-8"))
    by_id = {c["clientId"]: c for c in rendered["clients"]}
    assert by_id["console"]["secret"] == "a1b2c3d4e5f6"
    assert by_id["console"]["redirectUris"] == ["http://127.0.0.1:18087/auth/callback"]
    assert by_id["console"]["webOrigins"] == ["http://127.0.0.1:18087"]
    assert by_id["diagnosis-worker"]["secret"] == "worker-secret-01"
    assert by_id["console-service"]["secret"] == "console-svc-secret-02"
    assert by_id["mesh-intake"]["secret"] == "intake-secret-03"
    assert by_id["mesh-tools"]["secret"] == "tools-secret-04"
    assert "${KEYCLOAK_" not in (import_dir / "realm-mesh.json").read_text(encoding="utf-8")

    for secret_var in (
        "KEYCLOAK_CONSOLE_CLIENT_SECRET",
        "KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET",
        "KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET",
        "KEYCLOAK_INTAKE_CLIENT_SECRET",
        "KEYCLOAK_TOOLS_CLIENT_SECRET",
    ):
        bad_secret = subprocess.run(
            [bash, str(ENTRYPOINT_PATH)],
            env={**env, secret_var: 'bad"quote'},
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_secret.returncode != 0, secret_var

        missing_env = {k: v for k, v in env.items() if k != secret_var}
        missing = subprocess.run(
            [bash, str(ENTRYPOINT_PATH)],
            env=missing_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing.returncode != 0, secret_var

    bad_url = subprocess.run(
        [bash, str(ENTRYPOINT_PATH)],
        env={**env, "MESH_CONSOLE_PUBLIC_URL": "javascript:alert(1)"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_url.returncode != 0


def test_check_console_form_parser_and_env_reader(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "check_console", ROOT / "scripts/check-console.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    forms = mod.parse_forms(
        '<form id="kc-form-login" action="http://127.0.0.1:18089/auth?a=1&amp;b=2" method="POST">'
        '<input type="text" name="username" value="">'
        '<input type="hidden" name="csrf_token" value="tok-123">'
        "</form>"
    )
    assert len(forms) == 1
    assert forms[0]["action"] == "http://127.0.0.1:18089/auth?a=1&b=2"
    assert forms[0]["inputs"]["csrf_token"] == "tok-123"

    env_file = tmp_path / ".env.local"
    env_file.write_text(
        "# comment\nMESH_APPROVER_PASSWORD=pw1\nMESH_VIEWER_PASSWORD=pw2\n", "utf-8"
    )
    parsed = mod.read_env_file(env_file)
    assert parsed == {"MESH_APPROVER_PASSWORD": "pw1", "MESH_VIEWER_PASSWORD": "pw2"}
    with pytest.raises(SystemExit):
        mod.read_env_file(tmp_path / "missing.env")
