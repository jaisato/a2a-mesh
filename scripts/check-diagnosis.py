"""`make check` for diagnosis-agent: its signed card, then the five eval scenarios end to end.

Runs on the host against the loopback ports of `make up` (diagnosis-agent on 18092), in the
project environment:

    uv run --frozen python scripts/check-diagnosis.py

1. Verifies the served Agent Card with a2a-sdk against the local key from `make keys` (``kid`` =
   RFC 7638 thumbprint) and checks that a request without ``A2A-Version`` gets -32009.
2. Sends each ``evals/scenarios/*.json`` incident as ``diagnose-incident-input.v1`` over A2A
   JSON-RPC and expects a completed task whose artifacts all validate against their
   ``mesh.contract``, a plan within the scenario's skills, notice drafts written by the real Java
   comms-agent in exactly the policy languages, a completed report and a ``mesh.usage``.
"""

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from a2a.client.card_resolver import parse_agent_card
from a2a.utils.errors import JSON_RPC_ERROR_CODE_MAP, VersionNotSupportedError
from jwt import PyJWK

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


def _check(http: httpx.Client, scenario: dict[str, Any]) -> str:
    response = http.post("/", json=_send(scenario["incident"])).raise_for_status().json()
    task = response.get("result", {}).get("task")
    if task is None or task["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"{scenario['id']}: task did not complete: {json.dumps(response)[:400]}")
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


def main() -> int:
    parser = argparse.ArgumentParser(description="make check for diagnosis-agent")
    parser.add_argument("--url", default="http://127.0.0.1:18092")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/diagnosis-agent.pem")
    args = parser.parse_args()
    with httpx.Client(base_url=args.url, headers=VERSION, timeout=120) as http:
        _verify_card(http, args.key)
        for scenario in _scenarios():
            print(_check(http, scenario))
    print(f"diagnosis-agent: {len(_scenarios())} scenarios completed with drafts from comms-agent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
