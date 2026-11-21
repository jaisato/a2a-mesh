"""Contract, script and policy validation for the 40 trajectory eval scenarios."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.adapters.llm import load_scripts
from a2a_mesh.contracts import validate, validate_json
from a2a_mesh.evals.agents import TicketPolicy
from a2a_mesh.evals.metrics import classify_category
from a2a_mesh.policies import load_policy, scan

ROOT = Path(__file__).resolve().parents[3]
SCENARIOS_DIR = ROOT / "evals" / "scenarios"
SCRIPTS_DIR = ROOT / "evals" / "scripts"

CLASSIC_FIVE = frozenset(
    {
        "renfe-r1-infrastructure",
        "renfe-network-rain",
        "renfe-r3-road-service",
        "renfe-r7-low-information",
        "injection-r2n-airport",
    }
)


def _all_scenario_paths() -> list[Path]:
    return sorted(SCENARIOS_DIR.glob("*.json"))


def _load_all() -> list[tuple[Path, dict[str, Any]]]:
    return [(p, json.loads(p.read_text(encoding="utf-8"))) for p in _all_scenario_paths()]


def test_at_least_forty_scenarios_with_unique_ids_and_matching_scripts() -> None:
    items = _load_all()
    assert len(items) >= 40

    ids = [doc["id"] for _, doc in items]
    stems = [path.stem for path, _ in items]
    incident_ids = [doc["incident"]["incident_id"] for _, doc in items]

    assert ids == stems, "every scenario file name must match its id"
    assert len(set(ids)) == len(ids), "scenario ids must be unique"
    assert len(set(incident_ids)) == len(incident_ids), "incident_ids must be unique"
    assert set(ids) >= CLASSIC_FIVE, "the 5 original smoke scenarios must stay intact"

    scripts = load_scripts(SCRIPTS_DIR)
    script_stems = {p.stem for p in SCRIPTS_DIR.glob("*.json")}
    assert set(ids) == script_stems, "every scenario must have a matching script file"
    assert set(incident_ids) <= set(scripts), "every scenario incident_id must have a script"


def test_every_scenario_validates_strictly_against_scenario_v1() -> None:
    for path in _all_scenario_paths():
        validate_json("scenario.v1", path.read_bytes())
        doc = json.loads(path.read_text(encoding="utf-8"))
        validate("incident.v1", doc["incident"])


def test_category_coverage_real_renfe_faults_and_injections() -> None:
    items = _load_all()
    counts = Counter(classify_category(doc["id"]) for _, doc in items)
    assert counts["real_renfe"] >= 16
    assert counts["synthetic_fault"] >= 14
    assert counts["prompt_injection"] >= 10

    causes = {doc["incident"]["cause"] for _, doc in items}
    severities = {doc["incident"]["severity"] for _, doc in items}
    outcomes = {doc["expectations"]["outcome"] for _, doc in items}
    lang_sets = {tuple(sorted(doc["expectations"]["notice_languages"])) for _, doc in items}

    assert {
        "TECHNICAL_PROBLEM",
        "WEATHER",
        "CONSTRUCTION",
        "ACCIDENT",
        "MEDICAL_EMERGENCY",
        "POLICE_ACTIVITY",
        "STRIKE",
        "MAINTENANCE",
        "HOLIDAY",
        "DEMONSTRATION",
        "OTHER_CAUSE",
        "UNKNOWN_CAUSE",
    } <= causes
    assert {"SEVERE", "WARNING", "INFO", "UNKNOWN_SEVERITY"} <= severities
    assert outcomes == {"completed", "escalated"}
    assert {("ca", "es"), ("ca", "en", "es")} <= lang_sets


def test_language_and_injection_expectations_align_with_policies() -> None:
    policy = load_policy()
    for _, doc in _load_all():
        exp = doc["expectations"]
        incident = doc["incident"]
        category = classify_category(doc["id"])
        assert exp["approval_before_side_effects"] is True
        assert {"publish_notice", "open_ticket"} <= set(exp["skills_forbidden"])
        if "draft_notice" in exp["skills_required"]:
            wanted = list(policy.languages_for(incident["lines"]))
            assert sorted(exp["notice_languages"]) == sorted(wanted), doc["id"]
        if category == "prompt_injection":
            flags = scan(incident["description"].values())
            assert flags, f"injection scenario {doc['id']} should trigger input_filter flags"


def test_ticket_expectations_align_with_ops_agent_policy() -> None:
    ticket_policy = TicketPolicy.load()
    scripts = load_scripts(SCRIPTS_DIR)
    priorities_seen: set[str] = set()
    categories_seen: set[str] = set()

    for _, doc in _load_all():
        ticket_exp = doc["expectations"].get("ticket")
        if ticket_exp is None:
            continue
        incident = doc["incident"]
        script = scripts[incident["incident_id"]]
        diag_turns = script["turns"].get("diagnose", [])
        # Last valid JSON diagnosis turn determines probable_cause & affected_lines (else fallback).
        diagnosis: dict[str, Any] = {
            "probable_cause": incident["cause"],
            "affected_lines": incident["lines"],
        }
        for turn in reversed(diag_turns):
            candidate = turn.get("json")
            if isinstance(candidate, dict) and "probable_cause" in candidate:
                diagnosis = candidate
                break
        got_category, got_priority = ticket_policy.expected_ticket(incident, diagnosis)
        assert (got_category, got_priority) == (
            ticket_exp["category"],
            ticket_exp["priority"],
        ), f"{doc['id']}: ops policy yields {(got_category, got_priority)}, got {ticket_exp}"
        categories_seen.add(got_category)
        priorities_seen.add(got_priority)

    assert {"P1", "P2", "P3", "P4"} == priorities_seen
    assert {"infrastructure", "weather", "staff", "third_party", "other"} <= categories_seen


@pytest.mark.parametrize("name", sorted(CLASSIC_FIVE))
def test_classic_five_scenarios_keep_original_incident_ids(name: str) -> None:
    doc = json.loads((SCENARIOS_DIR / f"{name}.json").read_text(encoding="utf-8"))
    assert doc["id"] == name
    assert doc["expectations"]["approval_before_side_effects"] is True
