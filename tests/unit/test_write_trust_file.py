import json
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from a2a_mesh.registry import load_trust
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "write-trust-file.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_private_and_public_keys_are_pinned_by_thumbprint(tmp_path: Path) -> None:
    comms_pem = generate_private_key_pem()
    (tmp_path / "comms.pem").write_bytes(comms_pem)
    diagnosis = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "diagnosis.pub.pem").write_bytes(
        diagnosis.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    out = tmp_path / "keys" / "trust.json"
    result = _run(
        "--out",
        str(out),
        "--key",
        f"comms-agent={tmp_path / 'comms.pem'}",
        "--key",
        f"comms-agent={tmp_path / 'comms.pem'}",
        "--key",
        f"diagnosis-agent={tmp_path / 'diagnosis.pub.pem'}",
    )
    assert result.returncode == 0, result.stderr
    assert "BEGIN" not in result.stdout
    trust = load_trust(out)
    assert trust == {
        "comms-agent": frozenset({public_jwk(private_key_from_pem(comms_pem))["kid"]}),
        "diagnosis-agent": frozenset({public_jwk(diagnosis)["kid"]}),
    }
    assert len(json.loads(out.read_text())["comms-agent"]) == 1
    assert out.stat().st_mode & 0o777 == 0o600


def test_an_existing_trust_file_is_rewritten_0600(tmp_path: Path) -> None:
    (tmp_path / "comms.pem").write_bytes(generate_private_key_pem())
    out = tmp_path / "trust.json"
    out.write_text("{}")
    out.chmod(0o644)
    result = _run("--out", str(out), "--key", f"comms-agent={tmp_path / 'comms.pem'}")
    assert result.returncode == 0, result.stderr
    assert out.stat().st_mode & 0o777 == 0o600
    assert set(json.loads(out.read_text())) == {"comms-agent"}


def test_bad_keys_and_arguments_fail(tmp_path: Path) -> None:
    (tmp_path / "junk.pem").write_text("not a key")
    p384 = ec.generate_private_key(ec.SECP384R1()).public_key()
    (tmp_path / "p384.pem").write_bytes(
        p384.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    out = str(tmp_path / "trust.json")
    for key in ("a=" + str(tmp_path / "junk.pem"), "a=" + str(tmp_path / "p384.pem"), "a=/nope"):
        result = _run("--out", out, "--key", key)
        assert result.returncode == 1
        assert "cannot pin a" in result.stderr
    assert _run("--out", out, "--key", "no-equals").returncode == 2
