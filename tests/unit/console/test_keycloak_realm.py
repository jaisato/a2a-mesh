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


def test_realm_mesh_json_has_no_users_no_hardcoded_secrets_and_enforces_pkce() -> None:
    realm = json.loads(REALM_PATH.read_text(encoding="utf-8"))
    assert realm["realm"] == "mesh"
    assert realm["enabled"] is True
    assert "users" not in realm
    assert realm["registrationAllowed"] is False
    assert realm["bruteForceProtected"] is True
    assert realm["defaultSignatureAlgorithm"] == "RS256"
    assert 60 <= realm["accessTokenLifespan"] <= 600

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


def test_keycloak_entrypoint_renders_template_and_validates_inputs(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    fake_kc = tmp_path / "kc.sh"
    fake_kc.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$*\"\n", encoding="utf-8")
    fake_kc.chmod(0o755)
    import_dir = tmp_path / "import"

    env = {
        **os.environ,
        "KEYCLOAK_CONSOLE_CLIENT_SECRET": "a1b2c3d4e5f6",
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
    assert ok.stdout.strip() == "start --optimized --import-realm"
    rendered = json.loads((import_dir / "realm-mesh.json").read_text(encoding="utf-8"))
    client = rendered["clients"][0]
    assert client["secret"] == "a1b2c3d4e5f6"
    assert client["redirectUris"] == ["http://127.0.0.1:18087/auth/callback"]
    assert client["webOrigins"] == ["http://127.0.0.1:18087"]

    bad_secret = subprocess.run(
        [bash, str(ENTRYPOINT_PATH)],
        env={**env, "KEYCLOAK_CONSOLE_CLIENT_SECRET": 'bad"quote'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_secret.returncode != 0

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
