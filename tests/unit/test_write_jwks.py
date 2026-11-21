import json
import stat
import subprocess
import sys
from pathlib import Path

from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk
from a2a_mesh.security.approvals import is_test_only, parse_jwks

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
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document == {"keys": [expected]}
    assert not is_test_only(document)
    assert "mesh_test_only" not in expected
    assert "d" not in expected
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert expected["kid"] in result.stdout


def test_test_only_marks_the_key(tmp_path: Path) -> None:
    (tmp_path / "approver.pem").write_bytes(generate_private_key_pem())
    out = tmp_path / "approver-test.jwks.json"

    result = _run("--key", str(tmp_path / "approver.pem"), "--out", str(out), "--test-only")

    assert result.returncode == 0, result.stderr
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["keys"][0]["mesh_test_only"] is True
    assert is_test_only(document)


def test_combines_console_key_and_test_key_marked_test_only(tmp_path: Path) -> None:
    console_pem = generate_private_key_pem()
    test_pem = generate_private_key_pem()
    (tmp_path / "console.pem").write_bytes(console_pem)
    (tmp_path / "test.pem").write_bytes(test_pem)
    out = tmp_path / "approver-local.jwks.json"

    result = _run(
        "--key",
        str(tmp_path / "console.pem"),
        "--test-key",
        str(tmp_path / "test.pem"),
        "--out",
        str(out),
    )

    assert result.returncode == 0, result.stderr
    document = json.loads(out.read_text(encoding="utf-8"))
    console_jwk = public_jwk(private_key_from_pem(console_pem))
    test_jwk = {**public_jwk(private_key_from_pem(test_pem)), "mesh_test_only": True}
    assert document == {"keys": [console_jwk, test_jwk]}
    assert is_test_only(document)
    assert set(parse_jwks(document)) == {console_jwk["kid"], test_jwk["kid"]}


def test_refuses_duplicate_or_missing_keys(tmp_path: Path) -> None:
    pem = generate_private_key_pem()
    (tmp_path / "same.pem").write_bytes(pem)
    out = tmp_path / "dup.jwks.json"

    dup = _run(
        "--key",
        str(tmp_path / "same.pem"),
        "--test-key",
        str(tmp_path / "same.pem"),
        "--out",
        str(out),
    )
    empty = _run("--out", str(out))

    assert dup.returncode == 1
    assert "duplicate key kid" in dup.stderr
    assert empty.returncode == 1
    assert "at least one --key or --test-key" in empty.stderr
    assert not out.exists()


def test_refuses_a_file_that_is_not_a_private_key(tmp_path: Path) -> None:
    (tmp_path / "not-a-key.pem").write_text("hello", encoding="utf-8")

    result = _run("--key", str(tmp_path / "not-a-key.pem"), "--out", str(tmp_path / "out.json"))

    assert result.returncode == 1
    assert "cannot read" in result.stderr
    assert not (tmp_path / "out.json").exists()
