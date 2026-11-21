import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SECRET_KEYS = (
    "POSTGRES_PASSWORD",
    "KEYCLOAK_ADMIN_PASSWORD",
    "KEYCLOAK_DB_PASSWORD",
    "KEYCLOAK_CONSOLE_CLIENT_SECRET",
    "KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET",
    "KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET",
    "KEYCLOAK_INTAKE_CLIENT_SECRET",
    "KEYCLOAK_TOOLS_CLIENT_SECRET",
    "MESH_TEMPORAL_CODEC_KEY",
    "TEMPORAL_DB_PASSWORD",
    "TEMPORAL_VISIBILITY_DB_PASSWORD",
    "MESH_DIAGNOSIS_DB_PASSWORD",
    "MESH_COMMS_DB_PASSWORD",
    "MESH_OPS_DB_PASSWORD",
    "MESH_CONSOLE_DB_PASSWORD",
)
KEY_PATH = ".local/keys/console-approver.pem"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A throwaway copy of the repository layout the script expects."""
    (tmp_path / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "bootstrap.sh", tmp_path / "scripts" / "bootstrap.sh")
    return tmp_path


def _bootstrap(
    checkout: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, str(checkout / "scripts" / "bootstrap.sh")],
        capture_output=True,
        env={**os.environ, **(env or {})},
        text=True,
        check=False,
        cwd="/",
    )


def _read_env(checkout: Path) -> dict[str, str]:
    lines = (checkout / ".env.local").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_creates_private_env_file_with_random_secrets(checkout: Path) -> None:
    result = _bootstrap(checkout)

    assert result.returncode == 0, result.stderr
    env = _read_env(checkout)
    for key in SECRET_KEYS:
        assert re.fullmatch(r"[0-9a-f]{64}", env[key]), key
    assert len({env[key] for key in SECRET_KEYS}) == len(SECRET_KEYS)
    assert env["MESH_APPROVAL_SIGNING_KEY_PATH"] == KEY_PATH
    assert _mode(checkout / ".env.local") == 0o600
    assert _mode(checkout / ".local" / "keys") == 0o700


def test_never_prints_secrets(checkout: Path) -> None:
    result = _bootstrap(checkout)

    env = _read_env(checkout)
    for key in SECRET_KEYS:
        assert env[key] not in result.stdout
        assert env[key] not in result.stderr


def test_rerun_keeps_existing_values_and_fills_missing_ones(checkout: Path) -> None:
    env_file = checkout / ".env.local"
    env_file.write_text("POSTGRES_PASSWORD=chosen-by-hand\nCUSTOM=kept\n")
    env_file.chmod(0o644)

    first = _bootstrap(checkout)
    snapshot = env_file.read_text()
    second = _bootstrap(checkout)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    env = _read_env(checkout)
    assert env["POSTGRES_PASSWORD"] == "chosen-by-hand"
    assert env["CUSTOM"] == "kept"
    for key in set(SECRET_KEYS) - {"POSTGRES_PASSWORD"}:
        assert re.fullmatch(r"[0-9a-f]{64}", env[key]), key
    assert env_file.read_text() == snapshot
    assert _mode(env_file) == 0o600


def test_refuses_a_symlinked_env_file(
    checkout: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    target = tmp_path_factory.mktemp("elsewhere") / "secrets"
    target.write_text("")
    (checkout / ".env.local").symlink_to(target)

    result = _bootstrap(checkout)

    assert result.returncode != 0
    assert "symlink" in result.stderr
    assert target.read_text() == ""


def test_fails_naming_a_key_that_is_present_but_empty(checkout: Path) -> None:
    (checkout / ".env.local").write_text("POSTGRES_PASSWORD=\n")

    result = _bootstrap(checkout)

    assert result.returncode != 0
    assert "POSTGRES_PASSWORD" in result.stderr
    assert (checkout / ".env.local").read_text() == "POSTGRES_PASSWORD=\n"


def test_appends_on_a_new_line_when_the_file_lacks_a_trailing_newline(checkout: Path) -> None:
    (checkout / ".env.local").write_text("CUSTOM=kept")

    result = _bootstrap(checkout)

    assert result.returncode == 0, result.stderr
    env = _read_env(checkout)
    assert env["CUSTOM"] == "kept"
    assert re.fullmatch(r"[0-9a-f]{64}", env["POSTGRES_PASSWORD"])


def _stub_path(tmp_path: Path, name: str, body: str) -> str:
    """PATH that resolves ``name`` to a stub and everything else to the real tools."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    stub = stubs / name
    stub.write_text(f"#!/bin/sh\n{body}\n")
    stub.chmod(0o755)
    return f"{stubs}:{os.environ['PATH']}"


def test_fails_when_the_random_source_fails(checkout: Path, tmp_path: Path) -> None:
    path = _stub_path(tmp_path, "od", "exit 1")

    result = _bootstrap(checkout, {"PATH": path})

    assert result.returncode != 0
    assert "POSTGRES_PASSWORD=" not in (checkout / ".env.local").read_text()


def test_works_without_flock(checkout: Path, tmp_path: Path) -> None:
    stubs = tmp_path / "no-flock"
    stubs.mkdir()
    for tool in ("bash", "chmod", "dirname", "grep", "mkdir", "od", "tail", "tr"):
        real = shutil.which(tool)
        assert real is not None, tool
        (stubs / tool).symlink_to(real)

    result = _bootstrap(checkout, {"PATH": str(stubs)})

    assert result.returncode == 0, result.stderr
    assert "flock" in result.stderr
    assert re.fullmatch(r"[0-9a-f]{64}", _read_env(checkout)["POSTGRES_PASSWORD"])
