import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check-go-coverage.py"

FUNC_REPORT = """\
github.com/jaisato/a2a-mesh/services/ops-agent/internal/health/health.go:12:\tHandler\t100.0%
github.com/jaisato/a2a-mesh/services/ops-agent/cmd/ops-agent/main.go:20:\tmain\t0.0%
total:\t\t\t\t\t\t(statements)\t{total}%
"""


def _check(tmp_path: Path, report: str, *extra: str) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "coverage.txt"
    path.write_text(report)
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(path), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def test_passes_above_the_default_minimum(tmp_path: Path) -> None:
    result = _check(tmp_path, FUNC_REPORT.format(total="91.3"))

    assert result.returncode == 0, result.stderr
    assert "91.3%" in result.stdout
    assert "85.0%" in result.stdout


def test_passes_exactly_at_the_minimum(tmp_path: Path) -> None:
    result = _check(tmp_path, FUNC_REPORT.format(total="85.0"))

    assert result.returncode == 0, result.stderr


def test_fails_below_the_minimum(tmp_path: Path) -> None:
    result = _check(tmp_path, FUNC_REPORT.format(total="84.9"))

    assert result.returncode == 1
    assert "84.9%" in result.stderr


def test_honours_a_custom_minimum(tmp_path: Path) -> None:
    result = _check(tmp_path, FUNC_REPORT.format(total="91.3"), "--minimum", "95")

    assert result.returncode == 1
    assert "95.0%" in result.stderr


def test_rejects_a_report_without_a_total_line(tmp_path: Path) -> None:
    result = _check(tmp_path, "not a coverage report\n")

    assert result.returncode == 2
    assert "total" in result.stderr


def test_rejects_a_missing_report(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "absent.txt")],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "absent.txt" in result.stderr
