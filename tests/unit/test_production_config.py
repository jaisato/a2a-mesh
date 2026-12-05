"""Static invariant tests for production deployment assets (PR 15).

Verifies ``compose.prod.yaml``, ``.env.prod.example``, ``docker/versions.env``,
``.github/workflows/release.yml`` and ``infra/terraform/`` fail closed without needing live
Docker, GHCR or Cloudflare credentials.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
_SHA_REF = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*@[0-9a-f]{40}$")
_DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")


def _load_yaml(path: Path) -> dict[Any, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_compose_prod_invariants() -> None:
    base = _load_yaml(ROOT / "compose.yaml")
    prod = _load_yaml(ROOT / "compose.prod.yaml")
    services = prod["services"]

    # Zero published host ports in base OR production overlay (checked separately, no shadowing),
    # and no temporal-ui.
    assert "temporal-ui" not in base["services"]
    assert "temporal-ui" not in services
    for label, mapping in (("compose.yaml", base["services"]), ("compose.prod.yaml", services)):
        for name, cfg in mapping.items():
            assert "ports" not in cfg, f"{label}:{name} must never publish host ports in production"

    # Every service in compose.prod.yaml sets bounded memory+swap, pids_limit and log rotation.
    for name, svc in services.items():
        assert svc["mem_limit"] == svc["memswap_limit"], f"{name} must set memswap_limit==mem_limit"
        assert int(svc["pids_limit"]) > 0, f"{name} must set positive pids_limit"
        assert svc["logging"]["driver"] == "json-file", f"{name} must configure log rotation"

    # App services must pin MESH_ENV=production and GHCR image by release tag.
    app_services = (
        "comms-agent",
        "ops-agent",
        "mesh-tools",
        "diagnosis-agent",
        "diagnosis-worker",
        "console",
    )
    for name in app_services:
        svc = services[name]
        assert svc["image"].startswith("ghcr.io/jaisato/a2a-mesh/")
        assert "${MESH_IMAGE_TAG:?" in svc["image"]
        env = svc["environment"]
        assert env["MESH_ENV"] == "production"
        assert "MESH_AUTH_DISABLED" not in env
        assert "MESH_A2A_CONFORMANCE_SCENARIOS" not in env
        assert "MESH_FAULT_POINT" not in env

    # LLM services must use openai (never fake), and mesh-tools must use rodalies-pulse.
    for llm_svc in ("comms-agent", "diagnosis-worker"):
        assert services[llm_svc]["environment"]["MESH_LLM_PROVIDER"] == "openai"
    assert services["mesh-tools"]["environment"]["MESH_WORLD"] == "rodalies-pulse"

    # Keycloak uses prebuilt GHCR image and HTTPS public hostnames.
    assert services["keycloak"]["image"].startswith("ghcr.io/jaisato/a2a-mesh/keycloak:")
    assert services["keycloak"]["environment"]["KC_HOSTNAME"].startswith("https://")

    # Cloudflare Tunnel connector: hardened, nonroot, digest-pinned via versions.env, no CLI token.
    cf = services["cloudflared"]
    assert cf["image"] == "${CLOUDFLARED_IMAGE:?pass --env-file docker/versions.env}"
    assert cf["read_only"] is True
    assert cf["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in cf["security_opt"]
    assert cf["user"] == "65532:65532"
    assert "--token" not in cf["command"]
    assert "TUNNEL_TOKEN" in cf["environment"]
    assert cf["environment"]["TUNNEL_MANAGEMENT_DIAGNOSTICS"] == "false"

    # Production secrets use production-only console-approver.jwks.json, never approver-local.
    secrets = prod["secrets"]
    assert secrets["approval_jwks"]["file"].endswith("/console-approver.jwks.json")
    for secret_cfg in secrets.values():
        assert "approver-local" not in secret_cfg["file"]
        assert "approver-test" not in secret_cfg["file"]


def test_versions_env_pins_every_image_by_digest() -> None:
    lines = (ROOT / "docker/versions.env").read_text(encoding="utf-8").splitlines()
    images = {}
    for line in lines:
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.endswith("_IMAGE"):
            images[key] = val
    assert "CLOUDFLARED_IMAGE" in images
    for key, ref in images.items():
        assert _DIGEST_REF.search(ref), f"{key} is not pinned by @sha256 digest: {ref}"


def test_release_workflow_hardening_single_build_and_sha_pinning() -> None:
    wf = _load_yaml(ROOT / ".github/workflows/release.yml")
    triggers = wf.get("on", wf.get(True))
    assert isinstance(triggers, dict)
    assert triggers["push"]["tags"] == ["v*.*.*"]
    assert triggers["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True
    assert "schedule" not in triggers
    assert wf["permissions"] == {}

    job = wf["jobs"]["images"]
    assert job["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    matrix_names = {entry["name"] for entry in job["strategy"]["matrix"]["include"]}
    assert matrix_names == {"python", "comms-agent", "ops-agent", "keycloak"}

    steps = job["steps"]
    uses_refs = [s["uses"] for s in steps if "uses" in s]
    assert uses_refs
    for ref in uses_refs:
        assert _SHA_REF.match(ref), f"action in release.yml is not pinned by 40-char SHA: {ref}"
        assert not ref.startswith("actions/attest-sbom@"), "use actions/attest, not deprecated"

    # Single build-push-action step (loaded locally) prevents scan-then-rebuild TOCTOU.
    build_steps = [s for s in steps if s.get("uses", "").startswith("docker/build-push-action@")]
    assert len(build_steps) == 1
    assert build_steps[0]["with"]["load"] is True
    assert build_steps[0]["with"]["push"] is False

    # Metadata generates v-prefixed tags matching compose.prod.yaml and disables :latest.
    meta_step = next(s for s in steps if s.get("uses", "").startswith("docker/metadata-action@"))
    assert "latest=false" in meta_step["with"]["flavor"]
    assert "pattern=v{{version}}" in meta_step["with"]["tags"]
    assert "pattern=v{{major}}.{{minor}}" in meta_step["with"]["tags"]

    # Ordering: Build -> Trivy CRITICAL/HIGH gate -> SPDX SBOM -> Push scanned image -> Attest.
    step_names = [s.get("name", "") for s in steps]
    build_idx = next(i for i, n in enumerate(step_names) if "Build image once" in n)
    trivy_idx = next(i for i, n in enumerate(step_names) if "Trivy" in n)
    sbom_idx = next(i for i, n in enumerate(step_names) if "Generate SPDX SBOM" in n)
    push_idx = next(i for i, n in enumerate(step_names) if "Push exact scanned image" in n)
    prov_idx = next(i for i, n in enumerate(step_names) if "Attest SLSA" in n)
    attest_sbom_idx = next(i for i, n in enumerate(step_names) if "Attest SPDX SBOM" in n)
    assert build_idx < trivy_idx < sbom_idx < push_idx < prov_idx < attest_sbom_idx

    trivy_step = steps[trivy_idx]
    assert trivy_step["with"]["exit-code"] == "1"
    assert "CRITICAL" in trivy_step["with"]["severity"]
    assert "HIGH" in trivy_step["with"]["severity"]

    # Push tags and pushes the exact locally scanned image without rebuilding.
    assert "docker push" in steps[push_idx]["run"]
    assert "docker inspect" in steps[push_idx]["run"]


def test_trivy_exceptions_are_scoped_dated_and_justified() -> None:
    wf = _load_yaml(ROOT / ".github/workflows/release.yml")
    trivy_step = next(s for s in wf["jobs"]["images"]["steps"] if "Trivy" in s.get("name", ""))
    # The gate still fails on findings without a fix; exceptions only come from the reviewed file.
    assert trivy_step["with"]["ignore-unfixed"] is False
    assert trivy_step["with"]["trivyignores"] == ".trivyignore.yaml"

    ignores = _load_yaml(ROOT / ".trivyignore.yaml")
    assert set(ignores) == {"vulnerabilities"}
    entries = ignores["vulnerabilities"]
    assert len({entry["id"] for entry in entries}) == len(entries)
    for entry in entries:
        assert re.fullmatch(r"CVE-\d{4}-\d{4,}", entry["id"]), entry
        assert entry.get("purls") or entry.get("paths"), f"{entry['id']} covers every package"
        assert isinstance(entry.get("expired_at"), date), f"{entry['id']} never expires"
        assert entry.get("statement", "").strip(), f"{entry['id']} has no reason"


def test_terraform_cloudflare_config_invariants() -> None:
    versions_tf = (ROOT / "infra/terraform/versions.tf").read_text(encoding="utf-8")
    main_tf = (ROOT / "infra/terraform/main.tf").read_text(encoding="utf-8")
    outputs_tf = (ROOT / "infra/terraform/outputs.tf").read_text(encoding="utf-8")
    tfvars_example = (ROOT / "infra/terraform/terraform.tfvars.example").read_text(encoding="utf-8")

    # Pinned provider versions and no hardcoded secrets.
    assert 'version = "= 5.28.1"' in versions_tf
    assert 'version = "= 3.9.1"' in versions_tf
    assert "api_token" not in versions_tf
    assert "api_token" not in tfvars_example

    # Tunnel ingress routes console, keycloak and closes with mandatory http_status:404 catch-all.
    assert 'service  = "http://console:8080"' in main_tf
    assert 'service  = "http://keycloak:8080"' in main_tf
    assert 'service = "http_status:404"' in main_tf

    # Cloudflare Access protects BOTH console and Keycloak (/admin, /realms/master), sets
    # SameSite=Lax, and explicitly bypasses /avisos, /static and jwks.json.
    assert "domain                     = local.console_hostname" in main_tf
    assert "domain                     = local.auth_hostname" in main_tf
    assert main_tf.count('same_site_cookie_attribute = "lax"') == 2
    assert 'domain               = "${local.console_hostname}/avisos"' in main_tf
    assert 'domain               = "${local.console_hostname}/static"' in main_tf
    assert 'domain               = "${local.console_hostname}/.well-known/jwks.json"' in main_tf
    assert 'decision   = "bypass"' in main_tf
    assert 'decision   = "allow"' in main_tf

    # Tunnel token output must be marked sensitive.
    assert 'output "tunnel_token"' in outputs_tf
    assert "sensitive   = true" in outputs_tf
