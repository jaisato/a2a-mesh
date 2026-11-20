"""Fail when the Go statement coverage in a ``go tool cover -func`` report is below a minimum."""

import argparse
import sys
from pathlib import Path

DEFAULT_MINIMUM = 85.0


def total_coverage(report: str) -> float | None:
    """Return the percentage on the ``total:`` line, or ``None`` when the report has none."""
    for line in report.splitlines():
        if line.startswith("total:"):
            return float(line.split()[-1].rstrip("%"))
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="output of `go tool cover -func`")
    parser.add_argument("--minimum", type=float, default=DEFAULT_MINIMUM)
    args = parser.parse_args(argv)

    try:
        report = args.report.read_text()
    except OSError as error:
        print(f"Cannot read coverage report {args.report}: {error}", file=sys.stderr)
        return 2
    percent = total_coverage(report)
    if percent is None:
        print(f"No total line in coverage report {args.report}", file=sys.stderr)
        return 2
    message = f"Go statement coverage: {percent:.1f}% (required: {args.minimum:.1f}%)"
    if percent < args.minimum:
        print(message, file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
