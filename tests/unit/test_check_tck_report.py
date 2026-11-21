import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-tck-report.py"
EXPECTED = Path(__file__).resolve().parents[2] / "config" / "tck-expected-failures.json"


def _run(tmp_path: Path, statuses: dict[str, str], *extra: str) -> subprocess.CompletedProcess[str]:
    report = tmp_path / "compatibility.json"
    requirements = {name: {"level": "MUST", "status": status} for name, status in statuses.items()}
    report.write_text(json.dumps({"per_requirement": requirements}), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--report", str(report), "--agent", "ops-agent", *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_committed_expectation_is_only_the_known_false_positive() -> None:
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    assert {agent: sorted(failures) for agent, failures in expected.items()} == {
        "comms-agent": ["DM-SERIAL-001"],
        "ops-agent": ["DM-SERIAL-001"],
        "diagnosis-agent": [],
    }
    assert all(
        "a2a-tck#275" in reason for failures in expected.values() for reason in failures.values()
    )


def test_exactly_the_expected_failures_pass(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {"DM-SERIAL-001": "FAIL", "CORE-SEND-001": "PASS", "X": "SKIPPED"},
        "--pytest-status",
        "1",
    )
    assert result.returncode == 0, result.stderr
    assert "DM-SERIAL-001" in result.stdout


@pytest.mark.parametrize(
    ("statuses", "message"),
    [
        ({"DM-SERIAL-001": "FAIL", "CORE-SEND-001": "FAIL"}, "new TCK failure CORE-SEND-001"),
        ({"DM-SERIAL-001": "PASS"}, "DM-SERIAL-001 is expected to fail but did not"),
        ({"DM-SERIAL-001": "NOT TESTED"}, "DM-SERIAL-001 is expected to fail but did not"),
        ({"DM-SERIAL-001": "FAIL", "CORE-SEND-001": "ERROR"}, "new TCK failure CORE-SEND-001"),
        ({"DM-SERIAL-001": "FAIL", "CORE-SEND-001": "XFAIL"}, "new TCK failure CORE-SEND-001"),
        ({"DM-SERIAL-001": "FAIL", "CORE-SEND-001": "BOGUS"}, "new TCK failure CORE-SEND-001"),
    ],
)
def test_a_new_or_a_vanished_failure_fails(
    tmp_path: Path, statuses: dict[str, str], message: str
) -> None:
    result = _run(tmp_path, statuses)
    assert result.returncode == 1
    assert message in result.stderr


def test_a_broken_run_or_report_fails(tmp_path: Path) -> None:
    broken = _run(tmp_path, {"DM-SERIAL-001": "FAIL"}, "--pytest-status", "2")
    assert broken.returncode == 1
    assert "the TCK run broke" in broken.stderr
    missing = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--report",
            str(tmp_path / "absent.json"),
            "--agent",
            "ops-agent",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert "cannot read the TCK report" in missing.stderr
