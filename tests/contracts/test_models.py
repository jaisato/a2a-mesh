import json
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.contracts import (
    ActionPlan,
    ApprovalClaims,
    Budget,
    ContractError,
    DiagnoseIncidentInput,
    Diagnosis,
    Incident,
    NoticeDraft,
    TicketProposal,
    canonical_sha256,
)

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"
MODELS = (
    ActionPlan,
    ApprovalClaims,
    DiagnoseIncidentInput,
    Diagnosis,
    Incident,
    NoticeDraft,
    TicketProposal,
)


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _valid(contract: str, name: str) -> Any:
    return _load(FIXTURES / contract / "valid" / f"{name}.json")


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.CONTRACT)
def test_every_valid_fixture_parses_into_its_model(model: Any) -> None:
    paths = sorted((FIXTURES / model.CONTRACT / "valid").glob("*.json"))

    parsed = [model.parse(_load(path)) for path in paths]

    assert len(parsed) >= 3
    assert all(isinstance(item, model) for item in parsed)


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.CONTRACT)
def test_parsing_validates_first(model: Any) -> None:
    path = sorted((FIXTURES / model.CONTRACT / "invalid").glob("*.json"))[0]

    with pytest.raises(ContractError):
        model.parse(_load(path))


def test_incident_keeps_untrusted_text_and_defaults_stops() -> None:
    incident = Incident.parse(_valid("incident.v1", "r4-strike-gtfs-rt-minimal"))

    assert incident.lines == ("R4",)
    assert incident.stops == ()
    assert incident.detected_at == "2026-11-21T04:30:00Z"
    assert set(incident.description) == {"es"}


def test_diagnosis_nests_typed_impact_and_evidence() -> None:
    diagnosis = Diagnosis.parse(_valid("diagnosis.v1", "r2n-signalling-fault"))

    assert diagnosis.impact.estimated_delay_minutes == 20
    assert [item.tool for item in diagnosis.evidence] == ["line_status", "punctuality"]
    assert diagnosis.confidence == pytest.approx(0.82)


def test_action_plan_keeps_params_as_sent() -> None:
    plan = ActionPlan.parse(_valid("action-plan.v1", "notice-and-ticket"))

    assert [action.skill for action in plan.actions] == ["draft_notice", "propose_ticket"]
    assert plan.actions[1].params == {"category": "infrastructure", "priority": "P2"}


def test_notice_draft_carries_the_ai_disclosure() -> None:
    notice = NoticeDraft.parse(_valid("notice-draft.v1", "r2n-ca"))

    assert notice.ai_disclosure.generated is True
    assert notice.generated_by.agent == "comms-agent"
    assert notice.channels == ("web", "app", "station_display")


def test_approval_claims_bind_the_exact_payload_hash() -> None:
    claims = ApprovalClaims.parse(_valid("approval-claims.v1", "publish-notice"))
    approved = _valid("notice-draft.v1", "r2n-ca")

    assert claims.exp - claims.iat == 900
    assert claims.act.skill == "publish_notice"
    assert claims.act.payload_sha256 == canonical_sha256(approved)


def test_ticket_proposal_parses_lines_as_a_tuple() -> None:
    ticket = TicketProposal.parse(_valid("ticket-proposal.v1", "r2n-infrastructure-p2"))

    assert ticket.affected_lines == ("R2N",)
    assert ticket.priority == "P2"


def test_views_are_deeply_immutable_copies() -> None:
    raw = _valid("action-plan.v1", "notice-and-ticket")
    plan = ActionPlan.parse(raw)
    raw["actions"][0]["params"]["languages"].append("en")
    incident_raw = _valid("incident.v1", "r2n-signalling-fault")
    incident = Incident.parse(incident_raw)
    incident_raw["description"]["ca"] = "changed"

    assert plan.actions[0].params["languages"] == ("ca", "es")
    assert incident.description["ca"].startswith("Retards")
    with pytest.raises(TypeError):
        plan.actions[0].params["languages"] = ()  # type: ignore[index]
    with pytest.raises(TypeError):
        incident.description["ca"] = "x"  # type: ignore[index]


def test_from_json_parses_strictly_and_keeps_integers_integral() -> None:
    diagnosis = Diagnosis.from_json(
        (FIXTURES / "diagnosis.v1" / "valid" / "delay-written-as-float.json").read_bytes()
    )
    too_precise = (
        FIXTURES / "diagnosis.v1" / "invalid" / "confidence-more-precise-than-a-double.json"
    )

    assert diagnosis.impact.estimated_delay_minutes == 20
    assert isinstance(diagnosis.impact.estimated_delay_minutes, int)
    with pytest.raises(ContractError):
        Diagnosis.from_json(too_precise.read_bytes())


def test_diagnose_incident_input_budget_is_optional() -> None:
    with_budget = DiagnoseIncidentInput.parse(
        _valid("diagnose-incident-input.v1", "from-rodalies-pulse")
    )
    without = DiagnoseIncidentInput.parse(
        _valid("diagnose-incident-input.v1", "from-console-no-budget")
    )

    assert with_budget.budget == Budget(remaining_tokens=50000)
    assert with_budget.incident.incident_id == "rp-20261120-0742-r2n"
    assert without.budget is None
