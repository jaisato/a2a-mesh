"""`make trace-check`: end-to-end distributed trace continuity and privacy check against Jaeger v2.

Runs one fresh incident end to end against `make up-observability` (approving every proposed action
with scripts/approve-test.py), reads ``trace_id`` from ``incident-report.v2``, fetches the trace
from Jaeger v2's HTTP API (``/api/traces/<trace_id>``) and asserts:

1. One trace containing spans from all five services: ``mesh-diagnosis-agent``,
   ``mesh-diagnosis-worker``, ``mesh-tools``, ``mesh-comms-agent`` and ``mesh-ops-agent``.
2. Valid ``CHILD_OF`` parent/child links across every service boundary (agent -> worker,
   worker -> tools, worker -> comms, worker -> ops).
3. Zero forbidden content attributes (prompts, completions, raw messages, exception messages or
   stacktraces) and zero planted incident-text or approval-token leakage.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from a2a_mesh.contracts import validate

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_PATH = ROOT / "evals" / "scenarios" / "renfe-r1-infrastructure.json"
VERSION = {"A2A-Version": "1.0"}
TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

REQUIRED_SERVICES: frozenset[str] = frozenset(
    {
        "mesh-diagnosis-agent",
        "mesh-diagnosis-worker",
        "mesh-tools",
        "mesh-comms-agent",
        "mesh-ops-agent",
    }
)

REQUIRED_HOPS: tuple[tuple[str, str], ...] = (
    ("mesh-diagnosis-agent", "mesh-diagnosis-worker"),
    ("mesh-diagnosis-worker", "mesh-tools"),
    ("mesh-diagnosis-worker", "mesh-comms-agent"),
    ("mesh-diagnosis-worker", "mesh-ops-agent"),
)

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.prompt",
        "gen_ai.completion",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "input.value",
        "output.value",
        "prompt",
        "response",
        "llm.input",
        "llm.output",
        "exception.message",
        "exception.stacktrace",
    }
)


def _load_approve_test() -> Any:
    spec = importlib.util.spec_from_file_location("approve_test", ROOT / "scripts/approve-test.py")
    if spec is None or spec.loader is None:
        raise SystemExit("scripts/approve-test.py is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_trace(
    trace_id: str,
    payload: Mapping[str, Any],
    *,
    forbidden_values: Sequence[str] = (),
) -> dict[str, int]:
    """Validate one Jaeger ``/api/traces/<trace_id>`` payload; return span counts per service."""
    if not TRACE_ID_RE.fullmatch(trace_id):
        raise ValueError(f"invalid trace_id: {trace_id!r}")
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], Mapping):
        raise ValueError(f"expected exactly 1 trace for {trace_id}, got {len(data or [])}")
    trace_obj = data[0]
    if trace_obj.get("traceID") != trace_id:
        raise ValueError(f"traceID mismatch: {trace_obj.get('traceID')!r} != {trace_id!r}")
    processes = trace_obj.get("processes")
    spans = trace_obj.get("spans")
    if not isinstance(processes, Mapping) or not isinstance(spans, list) or not spans:
        raise ValueError("trace has no spans or processes")

    proc_service: dict[str, str] = {}
    for pid, proc in processes.items():
        if isinstance(proc, Mapping) and isinstance(proc.get("serviceName"), str):
            proc_service[str(pid)] = proc["serviceName"]

    counts: dict[str, int] = {}
    span_service: dict[str, str] = {}
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        span_id = str(span.get("spanID", ""))
        service = proc_service.get(str(span.get("processID", "")), "unknown")
        span_service[span_id] = service
        counts[service] = counts.get(service, 0) + 1

    missing = sorted(REQUIRED_SERVICES - set(counts))
    if missing:
        raise ValueError(f"missing services in trace {trace_id}: {missing} (have {sorted(counts)})")

    observed_hops: set[tuple[str, str]] = set()
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        child_service = proc_service.get(str(span.get("processID", "")), "unknown")
        for ref in span.get("references") or ():
            if not isinstance(ref, Mapping) or ref.get("refType") != "CHILD_OF":
                continue
            if ref.get("traceID") != trace_id:
                continue
            parent_id = str(ref.get("spanID", ""))
            parent_service = span_service.get(parent_id)
            if parent_service is None:
                raise ValueError(
                    f"broken CHILD_OF link on {span.get('operationName')!r}: "
                    f"parent {parent_id!r} not in trace"
                )
            observed_hops.add((parent_service, child_service))

        _check_privacy(span, forbidden_values)

    missing_hops = [hop for hop in REQUIRED_HOPS if hop not in observed_hops]
    if missing_hops:
        raise ValueError(
            f"missing cross-service parent/child links: {missing_hops} "
            f"(observed {sorted(observed_hops)})"
        )
    return counts


def _check_privacy(span: Mapping[str, Any], forbidden_values: Sequence[str]) -> None:
    op = str(span.get("operationName", ""))
    for secret in forbidden_values:
        if secret and secret in op:
            raise ValueError(f"secret leaked in span name {op!r}")
    for tag in span.get("tags") or ():
        if not isinstance(tag, Mapping):
            continue
        key = str(tag.get("key", ""))
        if key in FORBIDDEN_KEYS:
            raise ValueError(f"forbidden span attribute {key!r} on {op!r}")
        value = str(tag.get("value", ""))
        for secret in forbidden_values:
            if secret and secret in value:
                raise ValueError(f"secret leaked in span attribute {key!r} on {op!r}")
    for log in span.get("logs") or ():
        if not isinstance(log, Mapping):
            continue
        for field in log.get("fields") or ():
            if not isinstance(field, Mapping):
                continue
            key = str(field.get("key", ""))
            if key in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden event field {key!r} on {op!r}")
            value = str(field.get("value", ""))
            for secret in forbidden_values:
                if secret and secret in value:
                    raise ValueError(f"secret leaked in event field {key!r} on {op!r}")


def _fetch_token(env_file: Path, keycloak_url: str, scope: str) -> str:
    values: dict[str, str] = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    secret = (
        os.environ.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or values.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or ""
    ).strip()
    if not secret:
        raise SystemExit(
            f"KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET missing in {env_file}: run make bootstrap"
        )
    resp = httpx.post(
        f"{keycloak_url.rstrip('/')}/realms/mesh/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "console-service",
            "client_secret": secret,
            "scope": scope,
        },
        timeout=15.0,
    ).raise_for_status()
    return str(resp.json()["access_token"])


def _rpc(
    http: httpx.Client,
    method: str,
    params: dict[str, Any],
    *,
    bearer_token: str,
) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
    headers = {"Authorization": f"Bearer {bearer_token}"}
    return dict(http.post("/", json=body, headers=headers).raise_for_status().json())


def _wait_state(
    http: httpx.Client,
    task_id: str,
    until_not: set[str],
    *,
    review_token: str,
    timeout: float = 120.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task: dict[str, Any] = _rpc(http, "GetTask", {"id": task_id}, bearer_token=review_token)[
            "result"
        ]
        if task["status"]["state"] not in until_not:
            return task
        time.sleep(0.5)
    raise SystemExit(f"task {task_id} did not advance within {timeout:.0f} s")


def _run_incident(
    http: httpx.Client,
    approver: Any,
    approve_test: Any,
    *,
    diagnose_token: str,
    review_token: str,
) -> tuple[str, list[str]]:
    scenario = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
    incident = dict(scenario["incident"])
    incident["incident_id"] = f"{incident['incident_id']}:trace-{uuid.uuid4().hex[:8]}"
    canary = f"CANARY-TRACE-PRIVACY-{uuid.uuid4().hex[:8]}"
    description = dict(incident.get("description") or {})
    description["es"] = f"{description.get('es', 'Incidencia')} ({canary})"
    incident["description"] = description

    request = {"incident": incident, "requested_by": "make-trace-check"}
    validate("diagnose-incident-input.v1", request)
    message = {
        "messageId": str(uuid.uuid4()),
        "role": "ROLE_USER",
        "parts": [{"data": request, "mediaType": "application/json"}],
        "metadata": {"mesh.skill": "diagnose_incident"},
    }
    started = _rpc(http, "SendMessage", {"message": message}, bearer_token=diagnose_token)
    task: dict[str, Any] | None = started.get("result", {}).get("task")
    if task is None:
        raise SystemExit(f"SendMessage returned no task: {json.dumps(started)[:400]}")

    waiting = _wait_state(
        http, task["id"], {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}, review_token=review_token
    )
    review = approve_test.review_of(waiting)
    decisions = {action["action_id"]: ("approve", None) for action in review["actions"]}
    submission, signed = approve_test.decide(approver, review, decisions)
    answer = approve_test.submit(http, waiting, submission, bearer_token=review_token)
    if "error" in answer:
        raise SystemExit(f"review refused: {answer['error']['message']}")

    done = _wait_state(
        http,
        task["id"],
        {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_INPUT_REQUIRED"},
        review_token=review_token,
    )
    if done["status"]["state"] != "TASK_STATE_COMPLETED":
        raise SystemExit(f"incident did not complete: {json.dumps(done)[:400]}")

    reports = [
        artifact["parts"][0]["data"]
        for artifact in done["artifacts"]
        if artifact["metadata"].get("mesh.contract") == "incident-report.v2"
    ]
    if len(reports) != 1:
        raise SystemExit(f"expected 1 incident-report.v2 artifact, got {len(reports)}")
    report = reports[0]
    validate("incident-report.v2", report)
    trace_id = report.get("trace_id")
    if not isinstance(trace_id, str) or not TRACE_ID_RE.fullmatch(trace_id):
        raise SystemExit(f"incident-report.v2 has no valid trace_id: {trace_id!r}")

    forbidden = [canary]
    for token in (diagnose_token, review_token, *(tok for tok, _ in signed.values())):
        forbidden.append(token)
        parts = token.split(".")
        if len(parts) == 3:
            forbidden.append(parts[2])
    return trace_id, forbidden


def _poll_jaeger(
    jaeger: httpx.Client,
    trace_id: str,
    forbidden_values: Sequence[str],
    *,
    timeout: float = 45.0,
) -> dict[str, int]:
    deadline = time.monotonic() + timeout
    last_error = "trace not yet visible in Jaeger"
    while time.monotonic() < deadline:
        response = jaeger.get(f"/api/traces/{trace_id}")
        if response.status_code == 200:
            try:
                return verify_trace(trace_id, response.json(), forbidden_values=forbidden_values)
            except ValueError as error:
                last_error = str(error)
        else:
            last_error = f"Jaeger HTTP {response.status_code}"
        time.sleep(1.0)
    raise SystemExit(f"trace {trace_id} failed verification after {timeout:.0f} s: {last_error}")


def main() -> int:
    jaeger_port = os.environ.get("MESH_JAEGER_PORT", "18091")
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="make trace-check")
    parser.add_argument("--url", default="http://127.0.0.1:18092")
    parser.add_argument("--jaeger-url", default=f"http://127.0.0.1:{jaeger_port}")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args()

    approve_test = _load_approve_test()
    approver = approve_test.Approver()
    diagnose_token = _fetch_token(args.env_file, args.keycloak_url, "a2a:diagnose_incident")
    review_token = _fetch_token(args.env_file, args.keycloak_url, "a2a:review_incident")
    with (
        httpx.Client(base_url=args.url, headers=VERSION, timeout=120) as http,
        httpx.Client(base_url=args.jaeger_url, timeout=15) as jaeger,
    ):
        trace_id, forbidden = _run_incident(
            http,
            approver,
            approve_test,
            diagnose_token=diagnose_token,
            review_token=review_token,
        )
        counts = _poll_jaeger(jaeger, trace_id, forbidden, timeout=args.timeout)
    summary = ", ".join(f"{svc}={counts[svc]}" for svc in sorted(counts))
    print(f"trace-check ok: trace_id={trace_id} spans=({summary})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
