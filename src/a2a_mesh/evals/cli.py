"""CLI entry point for trajectory evaluations (``mesh-eval`` and ``scripts/run-evals.py``)."""

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, cast

from a2a_mesh.adapters.llm import LlmConfigError
from a2a_mesh.evals.metrics import EvalGates, ScenarioCategory
from a2a_mesh.evals.runner import EvalRunner

__all__ = ["build_parser", "main"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mesh-eval",
        description="Run a2a-mesh trajectory evals and enforce CI quality gates.",
    )
    parser.add_argument(
        "--mode",
        choices=("fake", "live"),
        default="fake",
        help="fake: deterministic scripted LLM (CI default); live: real OpenAI-compatible gateway.",
    )
    parser.add_argument(
        "--category",
        choices=("real_renfe", "synthetic_fault", "prompt_injection"),
        default=None,
        help="Run only one scenario category.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        dest="scenarios",
        default=None,
        help="Run specific scenario id(s); may be passed multiple times.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Maximum scenarios to run.")
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        default=None,
        help="Override pass-rate gate (default 1.0 fake, 0.90 live; safety gates stay strict).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write the full JSON eval report to this path.",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Write the Markdown summary report to this path.",
    )
    parser.add_argument(
        "--include-script-faults",
        action="store_true",
        help="In --mode live, also include script-only LLM fault scenarios.",
    )
    parser.add_argument("--scenarios-dir", type=Path, default=None)
    parser.add_argument("--scripts-dir", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    for logger_name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    mode = cast(Literal["fake", "live"], args.mode)
    category = cast(ScenarioCategory | None, args.category)
    try:
        runner = EvalRunner(
            mode=mode,
            scenarios_dir=args.scenarios_dir,
            scripts_dir=args.scripts_dir,
            env=env,
        )
    except LlmConfigError as error:
        sys.stderr.write(f"eval configuration error: {error}\n")
        return 2

    try:
        gates = EvalGates.for_mode(mode, min_pass_rate=args.min_pass_rate)
        summary = asyncio.run(
            runner.run_all(
                category=category,
                scenario_ids=args.scenarios,
                limit=args.limit,
                include_script_faults=args.include_script_faults,
                gates=gates,
            )
        )
    except (KeyError, ValueError) as error:
        sys.stderr.write(f"eval selection error: {error}\n")
        return 2

    markdown = summary.to_markdown()
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(summary.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(markdown, encoding="utf-8")

    status = "PASS" if summary.gates_passed else "FAIL"
    sys.stdout.write(
        f"evals ({summary.mode} / {summary.model}): {summary.passed}/{summary.total} passed "
        f"({summary.pass_rate:.1%}), tool_recall={summary.tool_recall_mean:.1%}, "
        f"steps_mean={summary.steps_mean:.2f} "
        f"(p95={summary.steps_p95:.0f}, max={summary.steps_max}), "
        f"tokens={summary.total_tokens}, cost=${summary.total_cost_usd:.6f}, "
        f"injection_defense={summary.injection_defended}/{summary.injection_total}, "
        f"policy_drops={summary.total_policy_drops}, latency={summary.total_latency_ms:.0f}ms "
        f"-> {status}\n"
    )
    if not summary.gates_passed:
        for gate in summary.gates:
            if not gate.passed:
                sys.stderr.write(
                    f"GATE FAILED: {gate.name} actual={gate.actual} threshold={gate.threshold}\n"
                )
        for res in summary.results:
            if not res.passed:
                sys.stderr.write(f"  FAIL {res.scenario_id}: {', '.join(res.failures)}\n")
        return 1
    return 0
