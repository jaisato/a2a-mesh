"""`make check` for diagnosis-agent: its signed card, then the five eval scenarios end to end,
human review included (scripts/approve-test.py plays the approver).

Runs on the host against the loopback ports of `make up` (diagnosis-agent on 18092), in the
project environment:

    uv run --frozen python scripts/check-diagnosis.py
    MESH_COMPOSE="docker compose ..." uv run --frozen python scripts/check-diagnosis.py --resume

1. Verifies the served Agent Card with a2a-sdk against the local key from `make keys` (``kid`` =
   RFC 7638 thumbprint) and checks that a request without ``A2A-Version`` gets -32009.
2. Sends each of the five core scenarios (``CORE_SCENARIOS`` under ``evals/scenarios/``) as
   ``diagnose-incident-input.v1`` over A2A
   JSON-RPC, expects the task back as ``working`` at once (the incident runs on Temporal) and polls
   ``GetTask`` until it waits for its review (``input-required`` with a ``review-request.v1``) and
   nothing of it is on comms' public board yet. The scripted approver then decides per scenario
   (approve all, an edit, reject all, two rounds, notices only; ``PLANS``) with approvals of the
   TEST key; the task must complete with artifacts that all validate against their
   ``mesh.contract``, notice drafts by the real Java comms-agent in exactly the policy languages,
   an ``incident-report.v2`` whose decisions match the plan, every published notice (as edited)
   and no rejected one on ``/public/notices``, one ticket per approved proposal, and the same
   result when each approval is presented again to comms or ops. Running it again on the
   same stack exercises deduplication: the incidents complete from their finished workflows.
3. ``--resume`` (``make resume-check``): kills diagnosis-worker mid-incident, while the run waits
   for its review and right after its first side effect, and expects the incident to finish
   without repeating any LLM activity or side effect (see ``_resume``).
4. ``--expiry`` (``make hitl-expiry-check``, timers shortened to seconds): nobody decides; the run
   reminds, escalates and ends ``expired`` with nothing published or opened.
"""

import argparse
import asyncio
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from a2a.client.card_resolver import parse_agent_card
from a2a.utils.errors import JSON_RPC_ERROR_CODE_MAP, VersionNotSupportedError
from jwt import PyJWK
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client

from a2a_mesh.contracts import validate
from a2a_mesh.policies import load_policy
from a2a_mesh.security import card_verifier, load_private_key, public_jwk

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ROOT / "evals" / "scenarios"
_SPEC = importlib.util.spec_from_file_location("approve_test", ROOT / "scripts/approve-test.py")
if _SPEC is None or _SPEC.loader is None:
    raise SystemExit("scripts/approve-test.py is missing")
approve_test = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(approve_test)
VERSION = {"A2A-Version": "1.0"}
VERSION_NOT_SUPPORTED = JSON_RPC_ERROR_CODE_MAP[VersionNotSupportedError]  # -32009


class _TokenCache:
    """Fetches and caches Keycloak OAuth2 client_credentials tokens per (client_id, scope)."""

    def __init__(self, keycloak_url: str, env_file: Path) -> None:
        self._token_url = f"{keycloak_url.rstrip('/')}/realms/mesh/protocol/openid-connect/token"
        values: dict[str, str] = {}
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        self._secrets: dict[str, str] = {
            "console-service": (
                os.environ.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
                or values.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
                or ""
            ).strip(),
            "diagnosis-worker": (
                os.environ.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
                or values.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
                or ""
            ).strip(),
        }
        missing = [cid for cid, secret in self._secrets.items() if not secret]
        if missing:
            raise SystemExit(
                f"missing Keycloak client secrets for {missing} in {env_file}: run make bootstrap"
            )
        self._cache: dict[tuple[str, str], tuple[str, float]] = {}

    def token(self, client_id: str, scope: str) -> str:
        key = (client_id, scope)
        cached = self._cache.get(key)
        now = time.monotonic()
        if cached is not None and cached[1] - 30.0 > now:
            return cached[0]
        resp = httpx.post(
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": self._secrets[client_id],
                "scope": scope,
            },
            timeout=15.0,
        ).raise_for_status()
        body = resp.json()
        access = str(body["access_token"])
        expires_in = float(body.get("expires_in", 300))
        self._cache[key] = (access, now + expires_in)
        return access

    def header(self, client_id: str, scope: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(client_id, scope)}"}


def _send(incident: dict[str, Any]) -> dict[str, Any]:
    request = {"incident": incident, "requested_by": "make-check"}
    validate("diagnose-incident-input.v1", request)
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{"data": request, "mediaType": "application/json"}],
                "metadata": {"mesh.skill": "diagnose_incident"},
            }
        },
    }


def _verify_card(http: httpx.Client, key_path: Path, tokens: _TokenCache) -> None:
    card = parse_agent_card(http.get("/.well-known/agent-card.json").raise_for_status().json())
    jwks = http.get("/.well-known/jwks.json").raise_for_status().json()
    pinned = public_jwk(load_private_key(key_path))["kid"]
    keys = {k["kid"]: PyJWK(k) for k in jwks["keys"] if k.get("kid") == pinned}
    if not keys or public_jwk(keys[pinned].key)["kid"] != pinned:
        raise SystemExit(f"the served JWKS does not hold the local key {pinned}")
    card_verifier(keys)(card)
    if "oauth2" not in card.security_schemes:
        raise SystemExit("diagnosis-agent card does not declare oauth2 securitySchemes")
    refused = http.post(
        "/",
        json=_send(_scenarios()[0]["incident"]),
        headers={"A2A-Version": "", **tokens.header("console-service", "a2a:diagnose_incident")},
    )
    error = refused.json().get("error") or {}
    if error.get("code") != VERSION_NOT_SUPPORTED:
        raise SystemExit(
            f"a request without A2A-Version was not refused with {VERSION_NOT_SUPPORTED}"
        )
    print(f"diagnosis-agent card verifies with a2a-sdk (kid {pinned}); no-version request refused")


CORE_SCENARIOS = (
    "injection-r2n-airport",
    "renfe-network-rain",
    "renfe-r1-infrastructure",
    "renfe-r3-road-service",
    "renfe-r7-low-information",
)


def _scenarios() -> list[dict[str, Any]]:
    paths = [SCENARIOS / f"{name}.json" for name in CORE_SCENARIOS]
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def _rpc(
    http: httpx.Client,
    method: str,
    params: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
    return dict(http.post("/", json=body, headers=headers).raise_for_status().json())


def until_terminal(
    http: httpx.Client,
    task_id: str,
    timeout: float = 120,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """``GetTask`` until the task leaves ``working``: waiting for its review or finished."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task: dict[str, Any] = _rpc(http, "GetTask", {"id": task_id}, headers=headers)["result"]
        if task["status"]["state"] not in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}:
            return task
        time.sleep(0.5)
    raise SystemExit(f"task {task_id} did not finish within {timeout:.0f} s")


def until_done(
    http: httpx.Client,
    task_id: str,
    timeout: float = 120,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """``GetTask`` until the task is finished (no longer working nor waiting for its review)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = until_terminal(http, task_id, deadline - time.monotonic(), headers=headers)
        if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
            return task
        time.sleep(0.5)
    raise SystemExit(f"task {task_id} did not finish within {timeout:.0f} s")


def start(http: httpx.Client, incident: dict[str, Any], tokens: _TokenCache) -> dict[str, Any]:
    """SendMessage, which must answer at once with the task in ``working``."""
    response = (
        http.post(
            "/",
            json=_send(incident),
            headers=tokens.header("console-service", "a2a:diagnose_incident"),
        )
        .raise_for_status()
        .json()
    )
    task: dict[str, Any] | None = response.get("result", {}).get("task")
    if task is None or task["status"]["state"] != "TASK_STATE_WORKING":
        raise SystemExit(f"{incident['incident_id']}: not working: {json.dumps(response)[:400]}")
    return task


type Plan = list[dict[str, tuple[str, Any]]]  # rounds of action id -> (decision, edited payload)


def _approve_all(review: dict[str, Any]) -> Plan:
    return [{a["action_id"]: ("approve", None) for a in review["actions"]}]


def _edit_first(review: dict[str, Any]) -> Plan:
    first, *rest = review["actions"]
    edited = {**first["payload"], "title": f"{first['payload']['title'][:100]} (revisat)"}
    return [{first["action_id"]: ("edit", edited), **_approve_all({"actions": rest})[0]}]


def _reject_all(review: dict[str, Any]) -> Plan:
    return [{a["action_id"]: ("reject", None) for a in review["actions"]}]


def _two_rounds(review: dict[str, Any]) -> Plan:
    first, *rest = review["actions"]
    return [{first["action_id"]: ("approve", None)}, _reject_all({"actions": rest})[0]]


def _notices_only(review: dict[str, Any]) -> Plan:
    return [
        {
            a["action_id"]: ("approve" if a["skill"] == "publish_notice" else "reject", None)
            for a in review["actions"]
        }
    ]


PLANS = {
    "renfe-r1-infrastructure": _approve_all,
    "renfe-network-rain": _edit_first,
    "renfe-r3-road-service": _reject_all,
    "renfe-r7-low-information": _two_rounds,
    "injection-r2n-airport": _notices_only,
}


def _artifacts(task: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_contract: dict[str, list[dict[str, Any]]] = {}
    for artifact in task["artifacts"]:
        contract = artifact["metadata"]["mesh.contract"]
        value = artifact["parts"][0]["data"]
        validate(contract, value)
        by_contract.setdefault(contract, []).append(value)
    return by_contract


def board(comms: httpx.Client) -> dict[str, dict[str, Any]]:
    """comms' public notice board: notice id -> notice (published notices only)."""
    notices = comms.get("/public/notices", params={"limit": 100}).raise_for_status().json()
    return {notice["notice_id"]: notice for notice in notices["notices"]}


def _skill(
    http: httpx.Client, skill: str, payload: dict[str, Any], tokens: _TokenCache
) -> dict[str, Any]:
    """One A2A call to comms or ops, as the workflow makes it; the finished task."""
    message = {
        "messageId": str(uuid.uuid4()),
        "role": "ROLE_USER",
        "parts": [{"data": payload, "mediaType": "application/json"}],
        "metadata": {"mesh.skill": skill},
    }
    headers = tokens.header("diagnosis-worker", f"a2a:{skill}")
    task: dict[str, Any] = _rpc(http, "SendMessage", {"message": message}, headers=headers)[
        "result"
    ]["task"]
    return until_terminal(http, task["id"], headers=headers)


def _await_round(
    http: httpx.Client, task_id: str, left: int, tokens: _TokenCache
) -> dict[str, Any]:
    """Until the run applied a round: waiting for ``left`` actions again, or finished."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        task = until_terminal(
            http, task_id, headers=tokens.header("console-service", "a2a:review_incident")
        )
        if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
            return task
        if len(approve_test.review_of(task)["actions"]) == left:
            return task
        time.sleep(0.3)
    raise SystemExit(f"task {task_id} did not apply its review round")


def _check(
    http: httpx.Client,
    comms: httpx.Client,
    ops: httpx.Client,
    approver: Any,
    scenario: dict[str, Any],
    tokens: _TokenCache,
) -> str:
    task = until_terminal(
        http,
        start(http, scenario["incident"], tokens)["id"],
        headers=tokens.header("console-service", "a2a:review_incident"),
    )
    if task["status"]["state"] == "TASK_STATE_COMPLETED":  # a second run: deduplicated
        report = _artifacts(task)["incident-report.v2"][0]
        return f"{scenario['id']}: deduplicated, the finished run answers ({report['outcome']})"
    review = approve_test.review_of(task)
    incident_id = scenario["incident"]["incident_id"]
    published_before = [n for n in board(comms).values() if n["incident_id"] == incident_id]
    if published_before:
        raise SystemExit(f"{scenario['id']}: notices on the board before any approval")
    plan = PLANS[scenario["id"]](review)
    decided: dict[str, tuple[str, Any]] = {}
    signed: dict[str, tuple[str, Any]] = {}
    left = len(review["actions"])
    for round_ in plan:
        submission, tokens_signed = approve_test.decide(approver, review, round_)
        answer = approve_test.submit(
            http,
            task,
            submission,
            bearer_token=tokens.token("console-service", "a2a:review_incident"),
        )
        if "error" in answer:
            raise SystemExit(f"{scenario['id']}: review refused: {answer['error']['message']}")
        decided |= round_
        signed |= tokens_signed
        left -= len(round_)
        task = _await_round(http, task["id"], left, tokens)
    done = until_done(
        http, task["id"], headers=tokens.header("console-service", "a2a:review_incident")
    )
    if done["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"{scenario['id']}: task did not complete: {json.dumps(done)[:400]}")
    by_contract = _artifacts(done)
    drafts = by_contract.get("notice-draft.v1", [])
    languages = sorted(draft["language"] for draft in drafts)
    wanted = sorted(load_policy().languages_for(scenario["incident"]["lines"]))
    if languages != wanted or {d["generated_by"]["agent"] for d in drafts} != {"comms-agent"}:
        raise SystemExit(f"{scenario['id']}: drafts {languages} (want {wanted} by comms-agent)")
    report = by_contract["incident-report.v2"][0]
    entries = {entry["action_id"]: entry for entry in report["review"]["decisions"]}
    expected = {"approve": {"published", "opened"}, "edit": {"published"}, "reject": {"rejected"}}
    for action_id, (decision, _) in decided.items():
        if (
            entries[action_id]["decision"] != decision
            or entries[action_id]["status"] not in expected[decision]
        ):
            raise SystemExit(f"{scenario['id']}: {action_id} ended {entries[action_id]}")
    shown = board(comms)
    actions = {a["action_id"]: a for a in review["actions"]}
    tickets = 0
    for action_id, (decision, edited) in decided.items():
        action = actions[action_id]
        if action["skill"] == "publish_notice":
            notice_id = action["payload"]["notice_id"]
            on_board = shown.get(notice_id)
            if (decision == "reject") != (on_board is None):
                raise SystemExit(
                    f"{scenario['id']}: {notice_id} on the board: {on_board is not None}"
                )
            if decision == "edit" and on_board is not None and on_board["title"] != edited["title"]:
                raise SystemExit(f"{scenario['id']}: the board shows {notice_id} unedited")
        elif decision != "reject":
            tickets += 1
    if len(by_contract.get("ticket-ref.v1", [])) != tickets:
        raise SystemExit(
            f"{scenario['id']}: {len(by_contract.get('ticket-ref.v1', []))} tickets, want {tickets}"
        )
    again = _present_again(comms, ops, actions, signed, by_contract, tokens)
    return (
        f"{scenario['id']}: {by_contract['diagnosis.v1'][0]['probable_cause']} "
        f"({report['diagnosis_source']}), review {[d for d, _ in decided.values()]} -> "
        f"{[e['status'] for e in report['review']['decisions']]}, "
        f"{len(by_contract.get('published-notice.v1', []))} published, {tickets} tickets, "
        f"{again} approvals presented again with the first result, outcome {report['outcome']}"
    )


def _present_again(
    comms: httpx.Client,
    ops: httpx.Client,
    actions: dict[str, Any],
    signed: dict[str, tuple[str, Any]],
    by_contract: dict[str, list[dict[str, Any]]],
    tokens: _TokenCache,
) -> int:
    """Each approval sent again by hand with its payload: the agent returns the first result."""
    published = {p["notice_id"]: p for p in by_contract.get("published-notice.v1", [])}
    opened = {t["external_ref"]: t for t in by_contract.get("ticket-ref.v1", [])}
    for action_id, (token, payload) in signed.items():
        if actions[action_id]["skill"] == "publish_notice":
            request = {"action_id": action_id, "notice": payload, "approval": token}
            result = _skill(comms, "publish_notice", request, tokens)
            first = published[payload["notice_id"]]
        else:
            request = {"action_id": action_id, "proposal": payload, "approval": token}
            result = _skill(ops, "open_ticket", request, tokens)
            first = opened[payload["dedupe_key"]]
        if result["status"]["state"] != "TASK_STATE_COMPLETED":
            raise SystemExit(f"{action_id}: presented again, ended {result['status']['state']}")
        if result["artifacts"][0]["parts"][0]["data"] != first:
            raise SystemExit(f"{action_id}: presented again, another result")
    return len(signed)


def _until_status(
    http: httpx.Client,
    task_id: str,
    text: str,
    tokens: _TokenCache,
    timeout: float = 120,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task: dict[str, Any] = _rpc(
            http,
            "GetTask",
            {"id": task_id},
            headers=tokens.header("console-service", "a2a:review_incident"),
        )["result"]
        status = task["status"]
        if any(part.get("text") == text for part in status.get("message", {}).get("parts", [])):
            return task
        time.sleep(0.2)
    raise SystemExit(f"task {task_id} never reported {text!r}")


async def _attempts(address: str, workflow_id: str) -> list[tuple[str, int]]:
    """(activity, attempt that finished) per scheduled activity, from the Temporal history."""
    client = await Client.connect(address)
    history = await client.get_workflow_handle(workflow_id).fetch_history()
    names = {
        e.event_id: e.activity_task_scheduled_event_attributes.activity_type.name
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    }
    return [
        (names[e.activity_task_started_event_attributes.scheduled_event_id], int(started.attempt))
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
        for started in [e.activity_task_started_event_attributes]
    ]


def _fresh(name: str, suffix: str) -> dict[str, Any]:
    scenario = next(s for s in _scenarios() if s["id"] == name)
    incident = {**scenario["incident"]}
    incident["incident_id"] = f"{incident['incident_id']}:{suffix}-{uuid.uuid4().hex[:8]}"
    return incident


def _worker(compose: list[str], fault: str = "") -> None:
    """Kill diagnosis-worker and start it again, with ``fault`` as its MESH_FAULT_POINT."""
    subprocess.run([*compose, "kill", "diagnosis-worker"], check=True)  # noqa: S603
    env = {**os.environ, "MESH_FAULT_POINT": fault}
    subprocess.run([*compose, "up", "--detach", "--wait", "diagnosis-worker"], check=True, env=env)  # noqa: S603


def _resume(
    http: httpx.Client,
    comms: httpx.Client,
    approver: Any,
    compose: list[str],
    temporal: str,
    tokens: _TokenCache,
) -> None:
    """`make resume-check`: the worker is killed three times; the incident still completes once.

    `make` starts diagnosis-worker with MESH_FAULT_POINT=worker.after:diagnose, so after the
    diagnose activity it takes no more work. It is killed there and started without the fault
    point; killed again while the run waits for its review and started with
    MESH_FAULT_POINT=side_effect.after_send, so after the approval it stops right after sending the
    first side effect; killed once more and started as `make up` left it. The incident must
    complete with the ledger of an uninterrupted run, no LLM activity started twice, every
    approved notice published once and the interrupted side effect resumed by its task id.
    """
    incident = _fresh("renfe-r1-infrastructure", "resume")
    task = start(http, incident, tokens)
    _until_status(http, task["id"], "diagnose finished", tokens)
    _worker(compose)
    waiting = _until_status(http, task["id"], "awaiting human review", tokens)
    _worker(compose, "side_effect.after_send")
    review = approve_test.review_of(waiting)
    submission, _ = approve_test.decide(
        approver, review, {a["action_id"]: ("approve", None) for a in review["actions"]}
    )
    answer = approve_test.submit(
        http,
        waiting,
        submission,
        bearer_token=tokens.token("console-service", "a2a:review_incident"),
    )
    if "error" in answer:
        raise SystemExit(f"resume: review refused: {answer['error']['message']}")
    _until_status(http, task["id"], "applying review decisions", tokens)
    time.sleep(3)  # the first side effect is sent and its remote task id heartbeated
    _worker(compose)
    done = until_done(
        http, task["id"], headers=tokens.header("console-service", "a2a:review_incident")
    )
    if done["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"resumed incident did not complete: {json.dumps(done)[:400]}")
    by_contract = _artifacts(done)
    wanted = sorted(load_policy().languages_for(incident["lines"]))
    if sorted(d["language"] for d in by_contract["notice-draft.v1"]) != wanted:
        raise SystemExit(f"resumed incident drafts are not exactly one set of {wanted}")
    report = by_contract["incident-report.v2"][0]
    ledger = [entry["step"] for entry in report["usage"] if entry["agent"] == "diagnosis-agent"]
    if ledger != ["gather_context", "gather_context", "diagnose", "plan_actions"]:
        raise SystemExit(f"unexpected LLM ledger after the resume: {ledger}")
    statuses = [entry["status"] for entry in report["review"]["decisions"]]
    if statuses != ["published"] * len(wanted) + ["opened"]:
        raise SystemExit(f"resumed side effects ended {statuses}")
    shown = board(comms)
    if not all(
        a["payload"]["notice_id"] in shown
        for a in review["actions"]
        if a["skill"] == "publish_notice"
    ):
        raise SystemExit("a resumed notice is not on the board")
    attempts = asyncio.run(_attempts(temporal, task["metadata"]["mesh.workflow_id"]))
    nodes = [(name, attempt) for name, attempt in attempts if name != "publish_task_state"]
    names = [name for name, _ in nodes if name != "side_effect"]
    effects = [attempt for name, attempt in nodes if name == "side_effect"]
    if len(set(names)) != len(names) or nodes[:2] != [("gather_context", 1), ("diagnose", 1)]:
        raise SystemExit(f"an activity ran twice or completed nodes were retried: {nodes}")
    if len(effects) != len(statuses) or effects[0] != 2 or set(effects[1:]) != {1}:
        raise SystemExit(f"side effects were not resumed once and only once: {nodes}")
    print(
        f"resume: worker killed after diagnose, during the review and after the first side effect; "
        f"incident {incident['incident_id']} completed; activities {nodes}; LLM ledger {ledger}; "
        f"side effects {statuses} (the first on its second attempt, resumed by task id)"
    )


def _expiry(http: httpx.Client, comms: httpx.Client, tokens: _TokenCache) -> None:
    """`make hitl-expiry-check`: nobody decides; reminded, escalated, expired, nothing done."""
    incident = _fresh("renfe-r1-infrastructure", "expiry")
    task = start(http, incident, tokens)
    review = approve_test.review_of(
        _until_status(http, task["id"], "awaiting human review", tokens)
    )
    for text, stage in (("review reminder", "reminded"), ("review escalated", "escalated")):
        if approve_test.review_of(_until_status(http, task["id"], text, tokens))["stage"] != stage:
            raise SystemExit(f"expiry: {text} without stage {stage}")
    done = until_done(
        http, task["id"], headers=tokens.header("console-service", "a2a:review_incident")
    )
    report = _artifacts(done)["incident-report.v2"][0]
    entries = report["review"]["decisions"]
    if report["outcome"] != "expired" or {(e["decision"], e["status"]) for e in entries} != {
        ("none", "expired")
    }:
        raise SystemExit(f"expiry: the run ended {report['outcome']} with {entries}")
    shown = board(comms)
    if any(a["payload"].get("notice_id") in shown for a in review["actions"]):
        raise SystemExit("expiry: a notice was published without approval")
    if _artifacts(done).get("ticket-ref.v1"):
        raise SystemExit("expiry: a ticket was opened without approval")
    print(
        f"expiry: {incident['incident_id']} reminded, escalated and expired; "
        f"{len(entries)} actions cancelled, nothing published or opened"
    )


def main() -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="make check / resume-check / hitl-expiry-check")
    parser.add_argument("--url", default="http://127.0.0.1:18092")
    parser.add_argument("--comms-url", default="http://127.0.0.1:18301")
    parser.add_argument("--ops-url", default="http://127.0.0.1:18302")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/diagnosis-agent.pem")
    parser.add_argument("--resume", action="store_true", help="kill the worker mid-incident")
    parser.add_argument("--expiry", action="store_true", help="let a review expire")
    parser.add_argument("--temporal", default="127.0.0.1:18090")
    args = parser.parse_args()
    approver = approve_test.Approver()
    tokens = _TokenCache(args.keycloak_url, args.env_file)
    with (
        httpx.Client(base_url=args.url, headers=VERSION, timeout=120) as http,
        httpx.Client(base_url=args.comms_url, headers=VERSION, timeout=60) as comms,
        httpx.Client(base_url=args.ops_url, headers=VERSION, timeout=60) as ops,
    ):
        if args.resume:
            _resume(
                http,
                comms,
                approver,
                shlex.split(os.environ["MESH_COMPOSE"]),
                args.temporal,
                tokens,
            )
            return 0
        if args.expiry:
            _expiry(http, comms, tokens)
            return 0
        _verify_card(http, args.key, tokens)
        for scenario in _scenarios():
            print(_check(http, comms, ops, approver, scenario, tokens))
    print(f"diagnosis-agent: {len(_scenarios())} scenarios reviewed and completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
