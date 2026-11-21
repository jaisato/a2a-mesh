"""A throwaway Postgres for store tests: the image Compose runs, pinned in docker/versions.env.

Docker is a requirement of ``make ci`` already (gitleaks and actionlint run in containers), and
GitHub's ubuntu runners have it, so the tests that need real row locking start this container
instead of trusting SQLite, which ignores ``SELECT ... FOR UPDATE``.
"""

import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from tests.support.graph import ROOT

PASSWORD = "store-tests-only"


def _image() -> str:
    for line in (ROOT / "docker" / "versions.env").read_text(encoding="utf-8").splitlines():
        if line.startswith("POSTGRES_IMAGE="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("POSTGRES_IMAGE is missing from docker/versions.env")


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@contextmanager
def postgres_url() -> Iterator[str]:
    """``postgresql+asyncpg://...`` of a fresh container on a loopback port; removed afterwards."""
    name = f"mesh-store-test-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "--detach", "--rm", "--name", name, "--env", f"POSTGRES_PASSWORD={PASSWORD}",
        "--publish", "127.0.0.1::5432", _image(),
    )  # fmt: skip
    try:
        port = _docker("port", name, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
        deadline = time.monotonic() + 60
        while subprocess.run(
            ["docker", "exec", name, "pg_isready", "--host", "127.0.0.1", "--username", "postgres"],
            capture_output=True,
            check=False,
        ).returncode:
            if time.monotonic() > deadline:
                raise TimeoutError("the test Postgres did not become ready in 60 s")
            time.sleep(0.5)
        yield f"postgresql+asyncpg://postgres:{PASSWORD}@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, check=False)
