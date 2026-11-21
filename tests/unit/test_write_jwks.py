import json
import stat
import subprocess
import sys
from pathlib import Path

from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "write-jwks.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_writes_only_the_public_key_pinned_by_thumbprint(tmp_path: Path) -> None:
    pem = generate_private_key_pem()
    (tmp_path / "approver.pem").write_bytes(pem)
    out = tmp_path / "keys" / "approver.jwks.json"

    result = _run("--key", str(tmp_path / "approver.pem"), "--out", str(out))

    assert result.returncode == 0, result.stderr
    expected = public_jwk(private_key_from_pem(pem))
    assert json.loads(out.read_text(encoding="utf-8")) == {"keys": [expected]}
    assert "mesh_test_only" not in expected
    assert "d" not in expected
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert expected["kid"] in result.stdout


def test_test_only_marks_the_key(tmp_path: Path) -> None:
    (tmp_path / "approver.pem").write_bytes(generate_private_key_pem())
    out = tmp_path / "approver-test.jwks.json"

    result = _run("--key", str(tmp_path / "approver.pem"), "--out", str(out), "--test-only")

    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["keys"][0]["mesh_test_only"] is True


def test_refuses_a_file_that_is_not_a_private_key(tmp_path: Path) -> None:
    (tmp_path / "not-a-key.pem").write_text("hello", encoding="utf-8")

    result = _run("--key", str(tmp_path / "not-a-key.pem"), "--out", str(tmp_path / "out.json"))

    assert result.returncode == 1
    assert "cannot read not-a-key.pem" in result.stderr
    assert not (tmp_path / "out.json").exists()
