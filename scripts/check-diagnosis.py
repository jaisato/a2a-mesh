"""`make check` for diagnosis-agent: its signed card, then the five eval scenarios end to end.

Runs on the host against the loopback ports of `make up` (diagnosis-agent on 18092), in the
project environment:

    uv run --frozen python scripts/check-diagnosis.py
    MESH_COMPOSE="docker compose ..." uv run --frozen python scripts/check-diagnosis.py --resume

1. Verifies the served Agent Card with a2a-sdk against the local key from `make keys` (``kid`` =
   RFC 7638 thumbprint) and checks that a request without ``A2A-Version`` gets -32009.
2. Sends each ``evals/scenarios/*.json`` incident as ``diagnose-incident-input.v1`` over A2A
   JSON-RPC, expects the task back as ``working`` at once (the incident runs on Temporal) and polls
   ``GetTask`` until it ends; it must complete with artifacts that all validate against their
   ``mesh.contract``, a plan within the scenario's skills, notice drafts written by the real Java
   comms-agent in exactly the policy languages, a completed report and a ``mesh.usage``. Running
   it again against the same stack exercises deduplication: the same incidents complete from
   their finished workflows.
3. ``--resume`` (``make resume-check``): kills diagnosis-worker mid-incident and expects the
   incident to finish without repeating any LLM activity (see ``_resume``).
"""

import argparse
import asyncio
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
VERSION = {"A2A-Version": "1.0"}
VERSION_NOT_SUPPORTED = JSON_RPC_ERROR_CODE_MAP[VersionNotSupportedError]  # -32009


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


def _verify_card(http: httpx.Client, key_path: Path) -> None:
    card = parse_agent_card(http.get("/.well-known/agent-card.json").raise_for_status().json())
    jwks = http.get("/.well-known/jwks.json").raise_for_status().json()
    pinned = public_jwk(load_private_key(key_path))["kid"]
    keys = {k["kid"]: PyJWK(k) for k in jwks["keys"] if k.get("kid") == pinned}
    if not keys or public_jwk(keys[pinned].key)["kid"] != pinned:
        raise SystemExit(f"the served JWKS does not hold the local key {pinned}")
    card_verifier(keys)(card)
    refused = http.post("/", json=_send(_scenarios()[0]["incident"]), headers={"A2A-Version": ""})
    error = refused.json().get("error") or {}
    if error.get("code") != VERSION_NOT_SUPPORTED:
        raise SystemExit(
            f"a request without A2A-Version was not refused with {VERSION_NOT_SUPPORTED}"
        )
    print(f"diagnosis-agent card verifies with a2a-sdk (kid {pinned}); no-version request refused")


def _scenarios() -> list[dict[str, Any]]:
    paths = sorted(SCENARIOS.glob("*.json"))
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def _rpc(http: httpx.Client, method: str, params: dict[str, Any]) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
    return dict(http.post("/", json=body).raise_for_status().json())


def until_terminal(http: httpx.Client, task_id: str, timeout: float = 120) -> dict[str, Any]:
    """``GetTask`` until the task leaves ``working`` (the workflow publishes every state)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task: dict[str, Any] = _rpc(http, "GetTask", {"id": task_id})["result"]
        if task["status"]["state"] not in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}:
            return task
        time.sleep(0.5)
    raise SystemExit(f"task {task_id} did not finish within {timeout:.0f} s")


def start(http: httpx.Client, incident: dict[str, Any]) -> dict[str, Any]:
    """SendMessage, which must answer at once with the task in ``working``."""
    response = http.post("/", json=_send(incident)).raise_for_status().json()
    task: dict[str, Any] | None = response.get("result", {}).get("task")
    if task is None or task["status"]["state"] != "TASK_STATE_WORKING":
        raise SystemExit(f"{incident['incident_id']}: not working: {json.dumps(response)[:400]}")
    return task


def _check(http: httpx.Client, scenario: dict[str, Any]) -> str:
    task = until_terminal(http, start(http, scenario["incident"])["id"])
    if task["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"{scenario['id']}: task did not complete: {json.dumps(task)[:400]}")
    by_contract: dict[str, list[dict[str, Any]]] = {}
    for artifact in task["artifacts"]:
        contract = artifact["metadata"]["mesh.contract"]
        value = artifact["parts"][0]["data"]
        validate(contract, value)
        by_contract.setdefault(contract, []).append(value)
    expected = scenario["expectations"]
    plan = by_contract["action-plan.v1"][0]
    skills = {action["skill"] for action in plan["actions"]}
    if not set(expected["skills_required"]) <= skills or skills & set(expected["skills_forbidden"]):
        raise SystemExit(f"{scenario['id']}: planned skills {sorted(skills)} break expectations")
    drafts = by_contract.get("notice-draft.v1", [])
    languages = sorted(draft["language"] for draft in drafts)
    wanted = sorted(load_policy().languages_for(scenario["incident"]["lines"]))
    if languages != wanted or {d["generated_by"]["agent"] for d in drafts} != {"comms-agent"}:
        raise SystemExit(f"{scenario['id']}: drafts {languages} (want {wanted} by comms-agent)")
    report = by_contract["incident-report.v1"][0]
    if report["outcome"] != "completed":
        raise SystemExit(
            f"{scenario['id']}: report outcome {report['outcome']}: {report['actions']}"
        )
    usage = task.get("metadata", {}).get("mesh.usage")
    if usage is None:
        raise SystemExit(f"{scenario['id']}: the task carries no mesh.usage")
    validate("usage.v1", {**usage, **{k: int(usage[k]) for k in ("input_tokens", "output_tokens")}})
    tools = [call["tool"] for call in report["tool_calls"]]
    return (
        f"{scenario['id']}: {by_contract['diagnosis.v1'][0]['probable_cause']} "
        f"({report['diagnosis_source']}), plan {sorted(skills)} ({report['plan_source']}), "
        f"drafts {languages} by {drafts[0]['generated_by']['model']}, tools {tools}, "
        f"{int(report['llm_calls'])} llm calls, {int(report['budget']['used_tokens'])} tokens, "
        f"{len(report['policy_drops'])} policy drops, flags {report['input_flags']}"
    )


def _until_status(http: httpx.Client, task_id: str, text: str, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = _rpc(http, "GetTask", {"id": task_id})["result"]["status"]
        if any(part.get("text") == text for part in status.get("message", {}).get("parts", [])):
            return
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


def _resume(http: httpx.Client, compose: list[str], temporal: str) -> None:
    """`make resume-check`: kill the worker once diagnose is done; the incident still completes.

    `make` starts diagnosis-worker with MESH_FAULT_POINT=worker.after:diagnose, so after the
    diagnose activity it takes no more work. The worker is killed with `docker compose kill`,
    started again without the fault point and the incident must complete with one set of drafts,
    the ledger of an uninterrupted run and no LLM activity started twice.
    """
    scenario = next(s for s in _scenarios() if s["id"] == "renfe-r1-infrastructure")
    incident = {**scenario["incident"]}
    incident["incident_id"] = f"{incident['incident_id']}:resume-{uuid.uuid4().hex[:8]}"
    task = start(http, incident)
    _until_status(http, task["id"], "diagnose finished")
    subprocess.run([*compose, "kill", "diagnosis-worker"], check=True)  # noqa: S603
    subprocess.run([*compose, "up", "--detach", "--wait", "diagnosis-worker"], check=True)  # noqa: S603
    done = until_terminal(http, task["id"])
    if done["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"resumed incident did not complete: {json.dumps(done)[:400]}")
    drafts = [a for a in done["artifacts"] if a["metadata"]["mesh.contract"] == "notice-draft.v1"]
    wanted = sorted(load_policy().languages_for(incident["lines"]))
    if sorted(a["parts"][0]["data"]["language"] for a in drafts) != wanted:
        raise SystemExit(f"resumed incident drafts are not exactly one set of {wanted}")
    report = next(
        a["parts"][0]["data"]
        for a in done["artifacts"]
        if a["metadata"]["mesh.contract"] == "incident-report.v1"
    )
    ledger = [entry["step"] for entry in report["usage"] if entry["agent"] == "diagnosis-agent"]
    if ledger != ["gather_context", "gather_context", "diagnose", "plan_actions"]:
        raise SystemExit(f"unexpected LLM ledger after the resume: {ledger}")
    attempts = asyncio.run(_attempts(temporal, task["metadata"]["mesh.workflow_id"]))
    nodes = [(name, attempt) for name, attempt in attempts if name != "publish_task_state"]
    names = [name for name, _ in nodes]
    if len(set(names)) != len(names) or nodes[:2] != [("gather_context", 1), ("diagnose", 1)]:
        raise SystemExit(f"an activity ran twice or completed nodes were retried: {nodes}")
    print(
        f"resume: worker killed after diagnose, incident {incident['incident_id']} completed; "
        f"activities {nodes}; LLM ledger {ledger}; drafts {wanted} once"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="make check / make resume-check for diagnosis")
    parser.add_argument("--url", default="http://127.0.0.1:18092")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/diagnosis-agent.pem")
    parser.add_argument("--resume", action="store_true", help="kill the worker mid-incident")
    parser.add_argument("--temporal", default="127.0.0.1:18090")
    args = parser.parse_args()
    with httpx.Client(base_url=args.url, headers=VERSION, timeout=120) as http:
        if args.resume:
            _resume(http, shlex.split(os.environ["MESH_COMPOSE"]), args.temporal)
            return 0
        _verify_card(http, args.key)
        for scenario in _scenarios():
            print(_check(http, scenario))
    print(f"diagnosis-agent: {len(_scenarios())} scenarios completed with drafts from comms-agent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
