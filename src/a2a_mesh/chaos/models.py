"""Domain models, batch builders, invariant verifiers and gates for ``make chaos``."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final

from a2a_mesh.contracts import validate

__all__ = [
    "SCENARIO_NAMES",
    "ChaosGateCheck",
    "ChaosGates",
    "ChaosSummary",
    "ScenarioChaosResult",
    "build_incident_batch",
    "summarize_chaos",
    "verify_unique_keys",
]

SCENARIO_NAMES: Final[tuple[str, ...]] = (
    "worker-after-diagnose",
    "worker-during-review",
    "worker-mid-side-effects",
    "comms-kill-mid-draft-and-publish",
    "ops-kill-mid-ticket",
    "diagnosis-and-tools-kill",
    "force-terminate-and-reconcile",
)


@dataclass(frozen=True, slots=True)
class ChaosGates:
    """Release-gate thresholds for the 7 x 50 chaos run."""

    min_recovery_rate: float = 1.0
    max_duplicate_notices: int = 0
    max_duplicate_tickets: int = 0
    max_open_workflows: int = 0
    max_unreconciled_tasks: int = 0

    def __post_init__(self) -> None:
        if not math.isfinite(self.min_recovery_rate) or not (0.0 < self.min_recovery_rate <= 1.0):
            raise ValueError("min_recovery_rate must be finite and in (0, 1]")
        for name in (
            "max_duplicate_notices",
            "max_duplicate_tickets",
            "max_open_workflows",
            "max_unreconciled_tasks",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")


@dataclass(frozen=True, slots=True)
class ChaosGateCheck:
    name: str
    passed: bool
    actual: str
    threshold: str


@dataclass(frozen=True, slots=True)
class ScenarioChaosResult:
    scenario: str
    total: int
    completed: int
    reconciled: int
    failed: int
    published_notices: int
    duplicate_notices: int
    opened_tickets: int
    duplicate_tickets: int
    open_workflows: int
    unreconciled_tasks: int
    kills_performed: int
    durable_draft_replays: int
    duration_seconds: float
    failures: tuple[str, ...] = ()
    expected_notices: int | None = None
    expected_tickets: int | None = None

    @property
    def recovered(self) -> int:
        return self.completed + self.reconciled

    @property
    def side_effects_complete(self) -> bool:
        notices_ok = (
            self.expected_notices is None or self.published_notices == self.expected_notices
        )
        tickets_ok = self.expected_tickets is None or self.opened_tickets == self.expected_tickets
        return notices_ok and tickets_ok

    @property
    def passed(self) -> bool:
        return (
            self.total > 0
            and self.recovered == self.total
            and self.failed == 0
            and self.duplicate_notices == 0
            and self.duplicate_tickets == 0
            and self.open_workflows == 0
            and self.unreconciled_tasks == 0
            and self.side_effects_complete
            and not self.failures
        )


@dataclass(frozen=True, slots=True)
class ChaosSummary:
    run_id: str
    incidents_per_scenario: int
    total_incidents: int
    total_completed: int
    total_reconciled: int
    total_failed: int
    recovery_rate: float
    total_published_notices: int
    total_duplicate_notices: int
    total_opened_tickets: int
    total_duplicate_tickets: int
    open_workflows: int
    unreconciled_tasks: int
    total_kills: int
    total_durable_draft_replays: int
    total_duration_seconds: float
    gates: tuple[ChaosGateCheck, ...]
    gates_passed: bool
    results: tuple[ScenarioChaosResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "incidents_per_scenario": self.incidents_per_scenario,
            "total_incidents": self.total_incidents,
            "total_completed": self.total_completed,
            "total_reconciled": self.total_reconciled,
            "total_failed": self.total_failed,
            "recovery_rate": round(self.recovery_rate, 6),
            "total_published_notices": self.total_published_notices,
            "total_duplicate_notices": self.total_duplicate_notices,
            "total_opened_tickets": self.total_opened_tickets,
            "total_duplicate_tickets": self.total_duplicate_tickets,
            "open_workflows": self.open_workflows,
            "unreconciled_tasks": self.unreconciled_tasks,
            "total_kills": self.total_kills,
            "total_durable_draft_replays": self.total_durable_draft_replays,
            "total_duration_seconds": round(self.total_duration_seconds, 2),
            "gates_passed": self.gates_passed,
            "gates": [asdict(g) for g in self.gates],
            "results": [asdict(r) for r in self.results],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Chaos Report ({self.run_id})",
            "",
            f"- **Incidents**: {self.total_completed + self.total_reconciled}/"
            f"{self.total_incidents} recovered ({self.recovery_rate * 100:.1f}%)",
            f"- **Duplicates**: notices={self.total_duplicate_notices}, "
            f"tickets={self.total_duplicate_tickets}",
            f"- **Open workflows**: {self.open_workflows} | "
            f"**Unreconciled tasks**: {self.unreconciled_tasks}",
            f"- **Kills injected**: {self.total_kills} | "
            f"**Durable draft replays**: {self.total_durable_draft_replays} | "
            f"**Duration**: {self.total_duration_seconds:.1f}s",
            f"- **Verdict**: {'PASS' if self.gates_passed else 'FAIL'}",
            "",
            "| Scenario | Total | Completed | Reconciled | Failed | Notices (dup) "
            "| Tickets (dup) | Kills | Open WF | Duration | Status |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for r in self.results:
            status = "PASS" if r.passed else "FAIL"
            lines.append(
                f"| `{r.scenario}` | {r.total} | {r.completed} | {r.reconciled} | {r.failed} | "
                f"{r.published_notices} ({r.duplicate_notices}) | "
                f"{r.opened_tickets} ({r.duplicate_tickets}) | "
                f"{r.kills_performed} | {r.open_workflows} | {r.duration_seconds:.1f}s | {status} |"
            )
        failed_scenarios = [r for r in self.results if r.failures or not r.side_effects_complete]
        if failed_scenarios:
            lines.extend(["", "## Scenario failures", ""])
            for r in failed_scenarios:
                notes = list(r.failures)
                if not r.side_effects_complete:
                    notes.append(
                        f"side_effects_incomplete:notices={r.published_notices}/{r.expected_notices},"
                        f"tickets={r.opened_tickets}/{r.expected_tickets}"
                    )
                lines.append(f"- `{r.scenario}`: {', '.join(notes)}")
        return "\n".join(lines) + "\n"


def build_incident_batch(
    base_scenarios: Sequence[Mapping[str, Any]],
    scenario_name: str,
    count: int,
    run_id: str,
) -> list[dict[str, Any]]:
    """Build ``count`` distinct valid incidents cycling over ``base_scenarios``."""
    if not base_scenarios:
        raise ValueError("base_scenarios must not be empty")
    if count < 1:
        raise ValueError("count must be >= 1")
    batch: list[dict[str, Any]] = []
    for idx in range(count):
        template = base_scenarios[idx % len(base_scenarios)]
        incident = copy.deepcopy(dict(template["incident"]))
        base_id = str(incident["incident_id"])
        incident["incident_id"] = f"{base_id}:chaos-{run_id}-{scenario_name[:12]}-{idx:03d}"
        validate("diagnose-incident-input.v1", {"incident": incident, "requested_by": "make-chaos"})
        batch.append(incident)
    return batch


def verify_unique_keys(
    keys: Sequence[str],
    *,
    expected_count: int | None = None,
) -> tuple[int, int]:
    """Return ``(unique_count, duplicate_count)``; raises if ``expected_count`` mismatches."""
    total = len(keys)
    unique = len(set(keys))
    duplicates = total - unique
    if expected_count is not None and unique != expected_count:
        raise ValueError(f"expected {expected_count} unique records, got {unique} (total={total})")
    return unique, duplicates


def summarize_chaos(
    results: Sequence[ScenarioChaosResult],
    *,
    run_id: str,
    incidents_per_scenario: int,
    gates: ChaosGates | None = None,
) -> ChaosSummary:
    thresholds = gates or ChaosGates()
    total_incidents = sum(r.total for r in results)
    total_completed = sum(r.completed for r in results)
    total_reconciled = sum(r.reconciled for r in results)
    total_failed = sum(r.failed for r in results)
    recovery_rate = (
        (total_completed + total_reconciled) / total_incidents if total_incidents else 0.0
    )
    total_published = sum(r.published_notices for r in results)
    total_dup_notices = sum(r.duplicate_notices for r in results)
    total_tickets = sum(r.opened_tickets for r in results)
    total_dup_tickets = sum(r.duplicate_tickets for r in results)
    if any(r.open_workflows < 0 for r in results):
        open_workflows = min(r.open_workflows for r in results)
    else:
        open_workflows = max((r.open_workflows for r in results), default=0)
    unreconciled = sum(r.unreconciled_tasks for r in results)
    total_kills = sum(r.kills_performed for r in results)
    total_replays = sum(r.durable_draft_replays for r in results)
    total_duration = sum(r.duration_seconds for r in results)
    scenario_failure_count = sum(
        len(r.failures) + (0 if r.side_effects_complete else 1) for r in results
    )

    checks = (
        ChaosGateCheck(
            "recovery_rate",
            total_incidents > 0 and recovery_rate >= thresholds.min_recovery_rate,
            f"{recovery_rate * 100:.1f}%",
            f">= {thresholds.min_recovery_rate * 100:.1f}%",
        ),
        ChaosGateCheck(
            "duplicate_notices",
            total_dup_notices <= thresholds.max_duplicate_notices,
            str(total_dup_notices),
            f"<= {thresholds.max_duplicate_notices}",
        ),
        ChaosGateCheck(
            "duplicate_tickets",
            total_dup_tickets <= thresholds.max_duplicate_tickets,
            str(total_dup_tickets),
            f"<= {thresholds.max_duplicate_tickets}",
        ),
        ChaosGateCheck(
            "open_workflows",
            0 <= open_workflows <= thresholds.max_open_workflows,
            str(open_workflows),
            f"0..{thresholds.max_open_workflows}",
        ),
        ChaosGateCheck(
            "unreconciled_tasks",
            unreconciled <= thresholds.max_unreconciled_tasks,
            str(unreconciled),
            f"<= {thresholds.max_unreconciled_tasks}",
        ),
        ChaosGateCheck(
            "scenario_failures",
            scenario_failure_count == 0,
            str(scenario_failure_count),
            "== 0",
        ),
    )
    return ChaosSummary(
        run_id=run_id,
        incidents_per_scenario=incidents_per_scenario,
        total_incidents=total_incidents,
        total_completed=total_completed,
        total_reconciled=total_reconciled,
        total_failed=total_failed,
        recovery_rate=recovery_rate,
        total_published_notices=total_published,
        total_duplicate_notices=total_dup_notices,
        total_opened_tickets=total_tickets,
        total_duplicate_tickets=total_dup_tickets,
        open_workflows=open_workflows,
        unreconciled_tasks=unreconciled,
        total_kills=total_kills,
        total_durable_draft_replays=total_replays,
        total_duration_seconds=total_duration,
        gates=checks,
        gates_passed=all(c.passed for c in checks),
        results=tuple(results),
    )
