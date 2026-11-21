"""The human review of an incident's side effects (PR 7, ADR-0007).

After the drafts (comms) and the ticket proposals (ops), the workflow proposes one side effect per
payload: ``publish_notice`` for each notice draft (action ``<draft action_id>-<language>``) and
``open_ticket`` for each proposal (its own ``action_id``), each bound to the agent that would run
it (the approval's ``aud``) and to the JCS SHA-256 of its payload. ``check_submission`` is the one
check of a ``review-submission.v1`` that the review Update's validator runs (rejecting before
anything enters the workflow history) and its handler runs again to record what it accepts: a
current review, known actions, each at most once, and for every approve or edit an approval that
verifies against the pinned approver keys (``a2a_mesh.security.approvals``) and binds this
incident, action, skill, agent and the exact payload (the edited one for an edit, after the edit
re-validates against its contract and keeps the identity of what it edits). Deterministic and
without I/O, as workflow code must be. The rest is activity code: ``execute_side_effect`` sends
one approved side effect through the policy gate, ``reviewed_report`` writes incident-report.v2.
"""

import hashlib
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final, cast

from cryptography.hazmat.primitives.asymmetric import ec

from a2a_mesh.adapters.a2a_client import AgentRejected, AgentUnavailable, InvalidAgentOutput
from a2a_mesh.contracts import CanonicalizationError, ContractError, canonical_sha256, validate
from a2a_mesh.diagnosis.graph import GraphDeps, IncidentState, call_agent, remaining_tokens
from a2a_mesh.diagnosis.graph import used_tokens as _used_tokens
from a2a_mesh.policies import ApprovalRequired
from a2a_mesh.registry import UntrustedAgentError
from a2a_mesh.security.approvals import ApprovalRejected, Binding, verify_approval

__all__ = [
    "REVIEW_REASONS",
    "SIDE_EFFECTS",
    "ReviewRejected",
    "check_submission",
    "execute_side_effect",
    "proposed_actions",
    "publish_action_id",
    "review_id",
    "reviewed_report",
]

# skill -> (input contract, output contract, payload key, payload contract, identity fields)
SIDE_EFFECTS: Final = {
    "publish_notice": (
        "publish-notice-input.v1",
        "published-notice.v1",
        "notice",
        "notice-draft.v1",
        # An edit changes the text and the channels; never the identity or the AI Act art. 50 label.
        ("notice_id", "incident_id", "action_id", "language", "ai_disclosure", "generated_by"),
    ),
    "open_ticket": (
        "open-ticket-input.v1",
        "ticket-ref.v1",
        "proposal",
        "ticket-proposal.v1",
        ("proposal_id", "incident_id", "action_id"),
    ),
}
REVIEW_REASONS: Final = (
    "submission_malformed",
    "review_stale",
    "action_unknown",
    "action_duplicate",
    "action_decided",
    "edit_invalid",
    "edit_identity",
    "approval_jti_reused",
    "approval_expiring",
)


class ReviewRejected(ValueError):  # noqa: N818 - a verdict on a submission, like ApprovalRejected
    """A submission the review must refuse; ``code`` is a fixed reason (never echoes input)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def review_id(workflow_id: str, run_id: str) -> str:
    """One review per run: ``rev-<the workflow id's hash>-<sha256(run id)[:12]>``.

    A failed run started again under the same workflow id gets another review, so a submission
    for the first one is stale there.
    """
    run = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:12]
    return f"rev-{workflow_id.removeprefix('incident-')}-{run}"


def publish_action_id(draft: Mapping[str, Any]) -> str:
    """One approval binds one payload, so each language of a notice is its own action."""
    return f"{draft['action_id']}-{draft['language']}"


def proposed_actions(
    drafts: Sequence[Mapping[str, Any]],
    proposals: Sequence[Mapping[str, Any]],
    agents: Mapping[str, str],
) -> list[dict[str, Any]]:
    """The side effects to review, notices first; ``agents``: skill -> agent that runs it."""
    actions = [
        {
            "action_id": publish_action_id(draft),
            "skill": "publish_notice",
            "agent": agents["publish_notice"],
            "payload": dict(draft),
            "payload_sha256": canonical_sha256(draft),
        }
        for draft in drafts
    ]
    actions += [
        {
            "action_id": proposal["action_id"],
            "skill": "open_ticket",
            "agent": agents["open_ticket"],
            "payload": dict(proposal),
            "payload_sha256": canonical_sha256(proposal),
        }
        for proposal in proposals
    ]
    return actions


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(
    item: Mapping[str, Any],
    action: Mapping[str, Any],
    incident_id: str,
    keys: Mapping[str, ec.EllipticCurvePublicKey],
    now: float,
    min_remaining: float,
) -> dict[str, Any]:
    """The decision on ``action`` as the workflow keeps it, after every check it needs."""
    decision = item["review"]["decision"]
    record: dict[str, Any] = {
        "action_id": action["action_id"],
        "skill": action["skill"],
        "agent": action["agent"],
        "decision": decision,
        "payload": action["payload"],
        "payload_sha256": action["payload_sha256"],
        "approval": item.get("approval"),
    }
    if decision == "reject":
        return record
    if decision == "edit":
        _, _, _, contract, identity = SIDE_EFFECTS[action["skill"]]
        edited = item["review"]["edited_payload"]
        try:
            validate(contract, edited)  # also tells a ticket from a notice
            payload_sha256 = canonical_sha256(edited)
        except (ContractError, CanonicalizationError):
            raise ReviewRejected("edit_invalid") from None
        if any(edited[field] != action["payload"][field] for field in identity):
            raise ReviewRejected("edit_identity")
        record |= {"payload": dict(edited), "payload_sha256": payload_sha256}
    binding = Binding(action["skill"], action["action_id"], incident_id, record["payload_sha256"])
    try:
        claims = verify_approval(
            item["approval"], binding, keys=keys, audience=action["agent"], now=now
        )
    except ApprovalRejected as rejection:
        raise ReviewRejected(rejection.code) from None
    if claims["exp"] - now < min_remaining:
        raise ReviewRejected("approval_expiring")  # it could expire before the agent sees it
    return record | {
        "approver": claims["sub"],
        "jti": claims["jti"],
        "approval_jti_sha256": _sha256(claims["jti"]),
    }


def _same(recorded: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
    """Whether ``item`` repeats the decision already recorded (a redelivered submission)."""
    review = item["review"]
    if review["decision"] != recorded["decision"] or item.get("approval") != recorded["approval"]:
        return False
    if review["decision"] != "edit":
        return True
    try:
        edited_sha256 = canonical_sha256(review["edited_payload"])
    except CanonicalizationError:
        return False
    return bool(edited_sha256 == recorded["payload_sha256"])


def check_submission(
    submission: object,
    *,
    review: Mapping[str, Any] | None,
    actions: Mapping[str, Mapping[str, Any]],
    decided: Mapping[str, Mapping[str, Any]],
    keys: Mapping[str, ec.EllipticCurvePublicKey],
    now: float,
    min_remaining: float = 0,
) -> list[dict[str, Any]]:
    """The new decisions of ``submission``, or ``ReviewRejected`` for the whole submission.

    An approval must still have ``min_remaining`` seconds before its ``exp`` when it is accepted,
    so it reaches the agent valid.

    ``review``: the open review (``review_id``, ``incident_id``, optional ``expires_at`` epoch
    seconds) or None once closed; ``actions`` every action of the review by id; ``decided`` the
    records already accepted. Repeating an accepted decision exactly is not an error and adds
    nothing; deciding it otherwise is.
    """
    try:
        validate("review-submission.v1", submission)
    except ContractError:
        raise ReviewRejected("submission_malformed") from None
    valid = cast("Mapping[str, Any]", submission)  # the schema guarantees the shape
    expires_at = review.get("expires_at") if review is not None else None
    if (
        review is None
        or valid["review_id"] != review["review_id"]
        or (expires_at is not None and now >= expires_at)
    ):
        raise ReviewRejected("review_stale")
    seen: set[str] = set()
    jtis = {r["jti"]: r["action_id"] for r in decided.values() if r.get("jti")}
    accepted: list[dict[str, Any]] = []
    for item in valid["decisions"]:
        action_id = item["review"]["action_id"]
        if action_id in seen:
            raise ReviewRejected("action_duplicate")
        seen.add(action_id)
        action = actions.get(action_id)
        if action is None:
            raise ReviewRejected("action_unknown")
        if action_id in decided:
            if not _same(decided[action_id], item):
                raise ReviewRejected("action_decided")
            continue
        record = _record(item, action, review["incident_id"], keys, now, min_remaining)
        jti = record.get("jti")
        if jti is not None:
            if jtis.get(jti, action_id) != action_id:
                raise ReviewRejected("approval_jti_reused")  # one jti binds one payload
            jtis[jti] = action_id
        accepted.append(record)
    return accepted


def _failure(error: Exception) -> dict[str, Any]:
    # The messages of these types are ours or fixed agent reason codes, never payload values.
    failure = {"status": "failed", "error": f"{type(error).__name__}: {error}"[:200]}
    if isinstance(error, AgentRejected) and error.reason is not None:
        failure["reason"] = error.reason  # approval_expired: the workflow may ask again
    return failure


async def execute_side_effect(
    deps: GraphDeps,
    record: Mapping[str, Any],
    *,
    message_id: str,
    task_id: str | None = None,
    on_task: Callable[[str], Awaitable[None]] | None = None,
    raise_unavailable: bool = False,
) -> dict[str, Any]:
    """Run one approved (or edited) side effect at the agent the approval names.

    The approval goes through ``PolicyEngine.authorize_delegation`` like every delegation, and the
    registry must still resolve the skill to the agent it was approved for: the token is never
    sent anywhere else. Any failure is a ``failed`` result; the agent re-verifies everything.
    """
    skill = record["skill"]
    input_contract, output_contract, key, _, _ = SIDE_EFFECTS[skill]
    request = {
        "action_id": record["action_id"],
        key: record["payload"],
        "approval": record["approval"],
    }
    try:
        endpoint = await deps.registry.resolve(skill)
        if endpoint.name != record["agent"]:
            raise UntrustedAgentError(endpoint.name, f"{skill} was approved for another agent")
        _, result = await call_agent(
            deps,
            skill,
            request,
            input_contract=input_contract,
            output_contract=output_contract,
            message_id=message_id,
            task_id=task_id,
            on_task=on_task,
            approval=record["approval"],
        )
        if len(result.outputs) != 1:
            raise InvalidAgentOutput(f"{endpoint.name} must return exactly one {output_contract}")
        output = result.outputs[0]
        payload = record["payload"]
        if skill == "publish_notice" and output["notice_id"] != payload["notice_id"]:
            raise InvalidAgentOutput("the published notice is not the approved one")
        if skill == "open_ticket" and output["external_ref"] != payload["dedupe_key"]:
            raise InvalidAgentOutput("the ticket is not the approved proposal")
    except AgentUnavailable as error:
        if raise_unavailable:
            raise
        return _failure(error)
    except (
        UntrustedAgentError,
        AgentRejected,
        InvalidAgentOutput,
        ContractError,
        ApprovalRequired,
    ) as error:
        return _failure(error)
    except Exception as error:  # noqa: BLE001 - the incident still reports every other action
        return {"status": "failed", "error": type(error).__name__}
    if skill == "publish_notice":
        return {"status": "published", "notice_id": output["notice_id"], "output": output}
    return {"status": "opened", "ticket_id": output["ticket_id"], "output": output}


def _outcome(actions: Iterable[Mapping[str, Any]], review: Mapping[str, Any] | None) -> str:
    decisions = review["decisions"] if review is not None else []
    if any(d["status"] == "expired" for d in decisions):
        return "expired"
    if any(a["status"] == "failed" for a in actions) or any(
        d["status"] == "failed" for d in decisions
    ):
        return "partial"
    return "completed"


def reviewed_report(state: IncidentState) -> IncidentState:
    """The ``incident-report.v2`` of a run with human review (the report activity of PR 7)."""
    actions = state.get("actions", [])
    review = state.get("review")
    used = _used_tokens(state["usage"])
    document: dict[str, Any] = {
        "incident_id": state["request"]["incident"]["incident_id"],
        "outcome": _outcome(actions, review),
        "diagnosis_source": state["diagnosis_source"],
        "plan_source": state["plan_source"],
        "input_flags": state["input_flags"],
        "steps": [*state["steps"], "report"],
        "llm_calls": state["llm_calls"],
        "tool_calls": [
            {"tool": r["tool"], "origin": r["origin"], "ok": r["ok"]} for r in state["tool_results"]
        ],
        "policy_drops": state["policy_drops"],
        "actions": actions,
        "budget": {
            "limit_tokens": state["budget_limit"],
            "used_tokens": min(used, 10_000_000),
            "remaining_tokens": remaining_tokens(state),
        },
        "usage": state["usage"],
    }
    if review is not None:
        document["review"] = review
    validate("incident-report.v2", document)
    return {"report": document, "report_contract": "incident-report.v2", "steps": ["report"]}
