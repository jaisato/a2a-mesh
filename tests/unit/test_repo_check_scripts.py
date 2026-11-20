"""Fail-closed behaviour of the repository check scripts (they refuse before Docker runs)."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PINNED = "zricethezav/gitleaks:v8.30.1@sha256:" + "0" * 64


def _git(cwd: Path, *args: str) -> None:
    git = shutil.which("git")
    assert git is not None
    subprocess.run(
        [git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _repo_with_scripts(path: Path, versions: str) -> Path:
    (path / "scripts").mkdir(parents=True)
    (path / "docker").mkdir()
    for script in ("scan-secrets.sh", "lint-workflows.sh"):
        shutil.copy2(ROOT / "scripts" / script, path / "scripts" / script)
    (path / "docker" / "versions.env").write_text(versions, encoding="utf-8")
    _git(path, "init", "-q", "-b", "main")
    _git(path, "add", "--", "scripts", "docker")
    _git(path, "commit", "-q", "-m", "first")
    (path / "second.txt").write_text("second\n", encoding="utf-8")
    _git(path, "add", "--", "second.txt")
    _git(path, "commit", "-q", "-m", "second")
    return path


def _run(script: Path) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run([bash, str(script)], capture_output=True, text=True, check=False)


def test_scan_refuses_a_shallow_clone(tmp_path: Path) -> None:
    origin = _repo_with_scripts(tmp_path / "origin", f"GITLEAKS_IMAGE={PINNED}\n")
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", "shallow")

    result = _run(tmp_path / "shallow" / "scripts" / "scan-secrets.sh")

    assert result.returncode != 0
    assert "shallow" in result.stderr


@pytest.mark.parametrize(
    ("script", "key"),
    [("scan-secrets.sh", "GITLEAKS_IMAGE"), ("lint-workflows.sh", "ACTIONLINT_IMAGE")],
)
def test_scripts_refuse_an_image_without_digest(tmp_path: Path, script: str, key: str) -> None:
    repo = _repo_with_scripts(tmp_path / "repo", f"{key}=example/image:latest\n")

    result = _run(repo / "scripts" / script)

    assert result.returncode != 0
    assert f"{key} must be pinned by digest" in result.stderr
