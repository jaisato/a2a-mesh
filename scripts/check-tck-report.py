#!/usr/bin/env python3
"""Compare an A2A TCK run with the failures this repository expects (``make conformance``).

    python3 scripts/check-tck-report.py --report .local/a2a-tck/reports/compatibility.json \
        --agent ops-agent [--expected config/tck-expected-failures.json] [--pytest-status N]

The run passes only when the failing requirements (any status other than PASS, SKIPPED or NOT
TESTED) are exactly the expected ones of the agent: a new failure fails, and so does an expected
failure that no longer fails (it was fixed upstream and must leave the file). pytest exit codes
other than 0 (all passed) and 1 (some tests failed) mean the run itself broke, which also fails.
Standard library only.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOT_FAILING = frozenset({"PASS", "SKIPPED", "NOT TESTED"})


def failed_requirements(report: dict[str, object]) -> set[str]:
    requirements = report.get("per_requirement")
    if not isinstance(requirements, dict):
        raise ValueError("the report has no per_requirement object")
    # Fail closed: only the statuses the TCK uses for a met or deliberately unexercised requirement
    # count as not failing; FAIL, ERROR, XFAIL or any status a future TCK adds counts as a failure.
    return {
        name for name, result in requirements.items() if result.get("status") not in NOT_FAILING
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--expected", type=Path, default=ROOT / "config/tck-expected-failures.json")
    parser.add_argument("--pytest-status", type=int, default=0)
    args = parser.parse_args(argv)
    if args.pytest_status not in (0, 1):
        print(
            f"{args.agent}: the TCK run broke (pytest exit {args.pytest_status})", file=sys.stderr
        )
        return 1
    try:
        failed = failed_requirements(json.loads(args.report.read_text(encoding="utf-8")))
        expected = set(json.loads(args.expected.read_text(encoding="utf-8")).get(args.agent, {}))
    except (OSError, ValueError, AttributeError) as error:
        print(f"{args.agent}: cannot read the TCK report: {error}", file=sys.stderr)
        return 1
    new, fixed = sorted(failed - expected), sorted(expected - failed)
    for name in new:
        print(f"{args.agent}: new TCK failure {name}", file=sys.stderr)
    for name in fixed:
        print(f"{args.agent}: {name} is expected to fail but did not:", end=" ", file=sys.stderr)
        print(f"remove it from {args.expected.name}", file=sys.stderr)
    if new or fixed:
        return 1
    listed = ", ".join(sorted(failed)) or "none"
    print(f"{args.agent}: TCK failures are exactly the expected ones ({listed})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
