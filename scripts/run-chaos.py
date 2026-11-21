"""`make chaos`: 7 failure scenarios x 50 incidents against the live Compose stack.

Verifies durability, idempotency, side-effect completeness and reconciliation across every service
kill and forced workflow termination:
  1. ``worker-after-diagnose``: kill ``diagnosis-worker`` mid-batch after diagnose starts.
  2. ``worker-during-review``: kill ``diagnosis-worker`` while 50 workflows wait at HITL review.
  3. ``worker-mid-side-effects``: kill ``diagnosis-worker`` mid-side-effect execution.
  4. ``comms-kill-mid-draft-and-publish``: kill ``comms-agent`` mid-draft & mid-publish + durable
     ``messageId`` replay check after restart.
  5. ``ops-kill-mid-ticket``: kill ``ops-agent`` mid-propose & mid-open ticket.
  6. ``diagnosis-and-tools-kill``: kill ``diagnosis-agent`` and ``mesh-tools`` mid-batch.
  7. ``force-terminate-and-reconcile``: forcefully terminate 50 active Temporal workflows and run
     ``mesh-reconcile`` inside ``diagnosis-agent`` to advance all stuck tasks to terminal state.

Proves 100% recovery (completed or reconciled), 100% side-effect completeness (every approved notice
and ticket persisted with outcome="completed"), 0 duplicate notices in ``mesh_comms``, 0 duplicate
tickets in ``mesh_ops`` and 0 open workflows left in Temporal.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import os
import shlex
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from temporalio.client import Client as TemporalClient
from temporalio.converter import DataConverter
from temporalio.service import RPCError, RPCStatusCode

from a2a_mesh.chaos import (
    SCENARIO_NAMES,
    ScenarioChaosResult,
    build_incident_batch,
    summarize_chaos,
    verify_unique_keys,
)
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.security import codec_from_env

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT / "evals" / "scenarios"
BASE_SCENARIO_IDS = (
    "renfe-r1-infrastructure",
    "renfe-network-rain",
    "renfe-r3-road-service",
    "renfe-r7-low-information",
    "injection-r2n-airport",
)
CORE_SERVICES = (
    "diagnosis-agent",
    "diagnosis-worker",
    "comms-agent",
    "ops-agent",
    "mesh-tools",
)
NON_RETRYABLE_REVIEW_ERRORS = frozenset(
    {
        "approval_payload",
        "approval_expired",
        "approval_expiring",
        "approval_jti_reused",
        "review_stale",
        "insufficient_scope",
        "submission_malformed",
        "action_unknown",
    }
)
VERSION = {"A2A-Version": "1.0"}

_SPEC = importlib.util.spec_from_file_location("approve_test", ROOT / "scripts/approve-test.py")
if _SPEC is None or _SPEC.loader is None:
    raise SystemExit("scripts/approve-test.py is missing")
approve_test = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(approve_test)


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


class _TokenCache:
    """Async-safe Keycloak client_credentials token cache per (client_id, scope)."""

    def __init__(self, keycloak_url: str, env: dict[str, str]) -> None:
        self._token_url = f"{keycloak_url.rstrip('/')}/realms/mesh/protocol/openid-connect/token"
        self._secrets = {
            "console-service": (
                os.environ.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
                or env.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
                or ""
            ).strip(),
            "diagnosis-worker": (
                os.environ.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
                or env.get("KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET")
                or ""
            ).strip(),
        }
        missing = [k for k, v in self._secrets.items() if not v]
        if missing:
            raise SystemExit(f"missing Keycloak client secrets for {missing}: run make bootstrap")
        self._cache: dict[tuple[str, str], tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    async def token(self, client: httpx.AsyncClient, client_id: str, scope: str) -> str:
        key = (client_id, scope)
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and cached[1] - 30.0 > now:
            return cached[0]
        async with self._lock:
            now = time.monotonic()
            cached = self._cache.get(key)
            if cached is not None and cached[1] - 30.0 > now:
                return cached[0]
            resp = await client.post(
                self._token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": self._secrets[client_id],
                    "scope": scope,
                },
                timeout=20.0,
            )
            resp.raise_for_status()
            body = resp.json()
            access = str(body["access_token"])
            expires_in = float(body.get("expires_in", 300))
            self._cache[key] = (access, now + expires_in)
            return access

    async def header(self, client: httpx.AsyncClient, client_id: str, scope: str) -> dict[str, str]:
        tok = await self.token(client, client_id, scope)
        return {**VERSION, "Authorization": f"Bearer {tok}"}


def _base_scenarios() -> list[dict[str, Any]]:
    return [
        json.loads((SCENARIOS_DIR / f"{name}.json").read_text(encoding="utf-8"))
        for name in BASE_SCENARIO_IDS
    ]


def _compose_run(
    compose: list[str],
    args: list[str],
    *,
    capture: bool = False,
    stdin: str | None = None,
) -> str:
    env = dict(os.environ)
    env.setdefault("COMPOSE_PROJECT_NAME", "a2a-mesh")
    env.setdefault("MESH_UID", str(os.getuid()))
    env.setdefault("MESH_GID", str(os.getgid()))
    proc = subprocess.run(  # noqa: S603
        [*compose, *args],
        input=stdin,
        env=env,
        check=True,
        capture_output=capture,
        text=True,
    )
    return proc.stdout if capture else ""


async def _kill_and_restart(compose: list[str], services: list[str]) -> int:
    """Kill and cleanly restart ``services`` in a worker thread without blocking the event loop."""

    def _do() -> None:
        _compose_run(compose, ["kill", *services])
        _compose_run(
            compose,
            ["up", "--detach", "--no-deps", "--wait", "--wait-timeout", "180", *services],
        )

    await asyncio.to_thread(_do)
    return len(services)


class _ManagedKill:
    """Schedules a delayed kill/restart; cancels cleanly if the phase fails before kill starts."""

    def __init__(self, compose: list[str], services: list[str], delay: float) -> None:
        self._started = asyncio.Event()
        self._task = asyncio.create_task(self._run(compose, services, delay))

    async def _run(self, compose: list[str], services: list[str], delay: float) -> int:
        await asyncio.sleep(delay)
        self._started.set()
        return await _kill_and_restart(compose, services)

    async def finish(self, *, cancel_if_unstarted: bool = False) -> int:
        if cancel_if_unstarted and not self._started.is_set():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            return 0
        return await self._task


async def _psql_keys(compose: list[str], incident_prefix: str) -> tuple[list[str], list[str]]:
    """Fetch logical notice and ticket keys from Postgres for ``incident_prefix``."""

    def _query() -> tuple[list[str], list[str]]:
        comms_out = _compose_run(
            compose,
            [
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "mesh_comms",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"pat={incident_prefix}",
                "-tA",
            ],
            stdin=(
                "SELECT incident_id || '|' || language "
                "FROM published_notices WHERE strpos(incident_id, :'pat') > 0;\n"
            ),
            capture=True,
        )
        ops_out = _compose_run(
            compose,
            [
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "mesh_ops",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"pat={incident_prefix}",
                "-tA",
            ],
            stdin=(
                "SELECT (proposal->>'incident_id') || '|' || (proposal->>'category') "
                "FROM tickets WHERE strpos(proposal->>'incident_id', :'pat') > 0;\n"
            ),
            capture=True,
        )
        notice_keys = [line.strip() for line in comms_out.splitlines() if line.strip()]
        ticket_keys = [line.strip() for line in ops_out.splitlines() if line.strip()]
        return notice_keys, ticket_keys

    return await asyncio.to_thread(_query)


async def _run_reconciler(compose: list[str]) -> dict[str, Any]:
    def _exec() -> dict[str, Any]:
        out = _compose_run(
            compose,
            ["exec", "-T", "diagnosis-agent", "mesh-reconcile", "--json"],
            capture=True,
        )
        return dict(json.loads(out))

    return await asyncio.to_thread(_exec)


async def _rpc_retry(
    http: httpx.AsyncClient,
    url: str,
    body: dict[str, Any],
    tokens: _TokenCache,
    client_id: str,
    scope: str,
    *,
    max_wait_seconds: float = 90.0,
) -> dict[str, Any]:
    """Send an A2A JSON-RPC call, retrying transient transport/5xx errors during container kills."""
    deadline = time.monotonic() + max_wait_seconds
    last_error = "timeout"
    while time.monotonic() < deadline:
        try:
            headers = await tokens.header(http, client_id, scope)
            resp = await http.post(url, json=body, headers=headers, timeout=30.0)
            if resp.status_code >= 500:
                last_error = f"HTTP {resp.status_code}"
                await asyncio.sleep(0.5)
                continue
            resp.raise_for_status()
            return dict(resp.json())
        except (httpx.HTTPError, OSError) as exc:
            last_error = f"{type(exc).__name__}"
            await asyncio.sleep(0.5)
    raise RuntimeError(f"RPC to {url} failed after {max_wait_seconds:.0f}s: {last_error}")


async def _start_incident(
    http: httpx.AsyncClient,
    diagnosis_url: str,
    incident: dict[str, Any],
    tokens: _TokenCache,
) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [
                    {
                        "data": {"incident": incident, "requested_by": "make-chaos"},
                        "mediaType": "application/json",
                    }
                ],
                "metadata": {"mesh.skill": "diagnose_incident"},
            }
        },
    }
    res = await _rpc_retry(
        http, f"{diagnosis_url}/", body, tokens, "console-service", "a2a:diagnose_incident"
    )
    task = res.get("result", {}).get("task")
    if not isinstance(task, dict) or not task.get("id"):
        raise RuntimeError(f"SendMessage did not return task: {str(res)[:200]}")
    return task


async def _wait_for_states(
    http: httpx.AsyncClient,
    diagnosis_url: str,
    task_id: str,
    target_states: set[str],
    tokens: _TokenCache,
    *,
    max_wait_seconds: float = 240.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max_wait_seconds
    last_state = "unknown"
    while time.monotonic() < deadline:
        res = await _rpc_retry(
            http,
            f"{diagnosis_url}/",
            {
                "jsonrpc": "2.0",
                "id": str(uuid.uuid4()),
                "method": "GetTask",
                "params": {"id": task_id},
            },
            tokens,
            "console-service",
            "a2a:review_incident",
            max_wait_seconds=min(60.0, max(5.0, deadline - time.monotonic())),
        )
        task = res.get("result")
        if isinstance(task, dict):
            last_state = str(task.get("status", {}).get("state", "unknown"))
            if last_state in target_states:
                return task
        await asyncio.sleep(0.35)
    raise RuntimeError(
        f"task {task_id} stayed in {last_state}, never reached {sorted(target_states)}"
    )


async def _approve_task(
    http: httpx.AsyncClient,
    diagnosis_url: str,
    task: dict[str, Any],
    approver: Any,
    tokens: _TokenCache,
) -> tuple[int, int]:
    """Approve every action in ``task`` and return ``(approved_notices, approved_tickets)``."""
    review = approve_test.review_of(task)
    actions = list(review["actions"])
    expected_notices = sum(1 for a in actions if a.get("skill") == "publish_notice")
    expected_tickets = sum(1 for a in actions if a.get("skill") == "open_ticket")
    decisions = {action["action_id"]: ("approve", None) for action in actions}
    submission, _ = approve_test.decide(approver, review, decisions)
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "taskId": task["id"],
                "contextId": task["contextId"],
                "role": "ROLE_USER",
                "parts": [{"data": submission, "mediaType": "application/json"}],
                "metadata": {"mesh.skill": "diagnose_incident"},
            }
        },
    }
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        res = await _rpc_retry(
            http, f"{diagnosis_url}/", body, tokens, "console-service", "a2a:review_incident"
        )
        if "error" not in res:
            return expected_notices, expected_tickets
        code = str(res["error"].get("message", ""))
        if code == "review_closed":
            return expected_notices, expected_tickets
        if code in NON_RETRYABLE_REVIEW_ERRORS:
            raise RuntimeError(f"approval for task {task['id']} refused with {code}")
        await asyncio.sleep(0.5)
    raise RuntimeError(f"approval for task {task['id']} never succeeded")


def _check_completed_report(task: dict[str, Any]) -> str | None:
    """Verify ``incident-report.v2`` has ``outcome == 'completed'`` and no failed decisions."""
    artifacts = task.get("artifacts") or []
    report: dict[str, Any] | None = None
    for art in artifacts:
        if isinstance(art, dict) and art.get("name") == "incident-report":
            parts = art.get("parts") or []
            if parts and isinstance(parts[0], dict) and isinstance(parts[0].get("data"), dict):
                report = parts[0]["data"]
                break
    if report is None:
        return f"{task.get('id')}:missing_incident_report"
    outcome = report.get("outcome")
    if outcome != "completed":
        return f"{task.get('id')}:report_outcome_{outcome}"
    review = report.get("review")
    if isinstance(review, dict):
        for dec in review.get("decisions") or []:
            if isinstance(dec, dict) and dec.get("status") not in {"published", "opened"}:
                return f"{task.get('id')}:decision_{dec.get('action_id')}_{dec.get('status')}"
    return None


async def _verify_durable_draft_replay(
    http: httpx.AsyncClient,
    comms_url: str,
    compose: list[str],
    tokens: _TokenCache,
    run_id: str,
) -> tuple[int, int]:
    """Send draft_notice, kill+restart comms-agent, resend same messageId, check exact replay."""
    fixture = json.loads(
        (
            ROOT / "contracts/fixtures/draft-notice-input.v1/valid/r4-strike-es-web-no-budget.json"
        ).read_text(encoding="utf-8")
    )
    fixed_msg_id = f"chaos-durable-draft-{run_id}"
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": fixed_msg_id,
                "role": "ROLE_USER",
                "parts": [{"data": fixture, "mediaType": "application/json"}],
                "metadata": {"mesh.skill": "draft_notice"},
            }
        },
    }
    first = await _rpc_retry(
        http, f"{comms_url}/", body, tokens, "diagnosis-worker", "a2a:draft_notice"
    )
    first_task = first.get("result", {}).get("task", {})
    if first_task.get("status", {}).get("state") != "TASK_STATE_COMPLETED":
        raise RuntimeError(f"durable draft first call did not complete: {first_task.get('status')}")
    first_artifacts = first_task.get("artifacts") or []
    if not first_artifacts:
        raise RuntimeError("durable draft first call returned empty artifacts")

    kills = await _kill_and_restart(compose, ["comms-agent"])

    body["id"] = str(uuid.uuid4())
    second = await _rpc_retry(
        http, f"{comms_url}/", body, tokens, "diagnosis-worker", "a2a:draft_notice"
    )
    second_task = second.get("result", {}).get("task", {})
    if second_task.get("status", {}).get("state") != "TASK_STATE_COMPLETED":
        raise RuntimeError(f"durable draft replay did not complete: {second_task.get('status')}")
    second_artifacts = second_task.get("artifacts") or []
    if not second_artifacts or [a["parts"] for a in first_artifacts] != [
        a["parts"] for a in second_artifacts
    ]:
        raise RuntimeError("durable draft_notice replay mismatch after comms-agent restart")

    def _count_draft_row() -> int:
        out = _compose_run(
            compose,
            [
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "mesh_comms",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"mid={fixed_msg_id}",
                "-tA",
            ],
            stdin="SELECT count(*) FROM drafted_messages WHERE message_id = :'mid';\n",
            capture=True,
        ).strip()
        return int(out)

    persisted = await asyncio.to_thread(_count_draft_row)
    if persisted != 1:
        raise RuntimeError(f"expected 1 drafted_messages row for {fixed_msg_id}, got {persisted}")
    return kills, 1


async def _count_open_workflows(temporal: TemporalClient, *, settle_seconds: float = 10.0) -> int:
    """Count running workflows, waiting briefly for Temporal SQL visibility to settle to zero."""
    deadline = time.monotonic() + settle_seconds
    count = 0
    while True:
        count = 0
        async for _ in temporal.list_workflows('ExecutionStatus = "Running"'):
            count += 1
        if count == 0 or time.monotonic() >= deadline:
            return count
        await asyncio.sleep(0.5)


async def _run_scenario(
    scenario_name: str,
    *,
    count: int,
    concurrency: int,
    run_id: str,
    diagnosis_url: str,
    comms_url: str,
    compose: list[str],
    temporal: TemporalClient,
    approver: Any,
    tokens: _TokenCache,
) -> ScenarioChaosResult:
    started = time.perf_counter()
    base = _base_scenarios()
    incidents = build_incident_batch(base, scenario_name, count, run_id)
    prefix = f"chaos-{run_id}-{scenario_name[:12]}-"
    sem = asyncio.Semaphore(concurrency)
    kills = 0
    durable_replays = 0
    failures: list[str] = []

    async with httpx.AsyncClient(timeout=60.0) as http:
        if scenario_name == "comms-kill-mid-draft-and-publish":
            k_dur, durable_replays = await _verify_durable_draft_replay(
                http, comms_url, compose, tokens, run_id
            )
            kills += k_dur

        if scenario_name == "force-terminate-and-reconcile":

            async def _start_one(inc: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    return await _start_incident(http, diagnosis_url, inc, tokens)

            tasks = await asyncio.gather(*(_start_one(inc) for inc in incidents))
            await asyncio.sleep(2.0)

            async def _terminate_one(inc: dict[str, Any]) -> None:
                async with sem:
                    wid = workflow_id(str(inc["incident_id"]))
                    try:
                        await temporal.get_workflow_handle(wid).terminate(
                            reason="chaos_forced_termination"
                        )
                    except RPCError as err:
                        if err.status != RPCStatusCode.NOT_FOUND:
                            raise

            await asyncio.gather(*(_terminate_one(inc) for inc in incidents))
            await asyncio.sleep(1.0)

            rec = await _run_reconciler(compose)
            reconciled = 0
            failed = 0

            async def _verify_terminal(t: dict[str, Any]) -> str:
                async with sem:
                    res = await _rpc_retry(
                        http,
                        f"{diagnosis_url}/",
                        {
                            "jsonrpc": "2.0",
                            "id": str(uuid.uuid4()),
                            "method": "GetTask",
                            "params": {"id": t["id"]},
                        },
                        tokens,
                        "console-service",
                        "a2a:review_incident",
                    )
                    return str(res["result"]["status"]["state"])

            states = await asyncio.gather(*(_verify_terminal(t) for t in tasks))
            for st in states:
                if st == "TASK_STATE_FAILED":
                    reconciled += 1
                else:
                    failed += 1
                    failures.append(f"unreconciled_state:{st}")

            if int(rec.get("reconciled_failed", 0)) < count:
                failures.append(f"reconciler_failed_count:{rec.get('reconciled_failed')}<{count}")
            after_rec = await _run_reconciler(compose)
            notice_keys, ticket_keys = await _psql_keys(compose, prefix)
            pub, dup_n = verify_unique_keys(notice_keys)
            tkt, dup_t = verify_unique_keys(ticket_keys)
            open_wf = await _count_open_workflows(temporal)
            unreconciled = (
                int(rec.get("still_running", 0))
                + int(rec.get("skipped_no_workflow", 0))
                + int(after_rec.get("checked_tasks", 0))
            )
            if pub != 0 or tkt != 0:
                failures.append(f"unexpected_side_effects:notices={pub},tickets={tkt}")
            return ScenarioChaosResult(
                scenario=scenario_name,
                total=count,
                completed=0,
                reconciled=reconciled,
                failed=failed,
                published_notices=pub,
                duplicate_notices=dup_n,
                opened_tickets=tkt,
                duplicate_tickets=dup_t,
                open_workflows=open_wf,
                unreconciled_tasks=unreconciled,
                kills_performed=kills,
                durable_draft_replays=durable_replays,
                duration_seconds=round(time.perf_counter() - started, 2),
                failures=tuple(failures[:10]),
                expected_notices=0,
                expected_tickets=0,
            )

        # Standard kill-and-resume scenarios (1..6)
        async def _submit_all() -> list[dict[str, Any]]:
            async def _one(inc: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    return await _start_incident(http, diagnosis_url, inc, tokens)

            return await asyncio.gather(*(_one(inc) for inc in incidents))

        phase1_kill: _ManagedKill | None = None
        if scenario_name == "worker-after-diagnose":
            phase1_kill = _ManagedKill(compose, ["diagnosis-worker"], 1.5)
        elif scenario_name == "comms-kill-mid-draft-and-publish":
            phase1_kill = _ManagedKill(compose, ["comms-agent"], 1.5)
        elif scenario_name == "ops-kill-mid-ticket":
            phase1_kill = _ManagedKill(compose, ["ops-agent"], 1.5)
        elif scenario_name == "diagnosis-and-tools-kill":
            phase1_kill = _ManagedKill(compose, ["diagnosis-agent", "mesh-tools"], 1.2)

        phase1_failed = False
        try:
            started_tasks = await _submit_all()

            async def _wait_review(t: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    return await _wait_for_states(
                        http,
                        diagnosis_url,
                        t["id"],
                        {"TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED", "TASK_STATE_FAILED"},
                        tokens,
                    )

            waiting_tasks = await asyncio.gather(*(_wait_review(t) for t in started_tasks))
        except BaseException:
            phase1_failed = True
            raise
        finally:
            if phase1_kill is not None:
                kills += await phase1_kill.finish(cancel_if_unstarted=phase1_failed)

        # Phase 2: worker-during-review kill while all workflows sit at INPUT_REQUIRED.
        if scenario_name == "worker-during-review":
            kills += await _kill_and_restart(compose, ["diagnosis-worker"])

        # Phase 3: approve all waiting tasks, injecting side-effect kills mid-flight where needed.
        phase3_kill: _ManagedKill | None = None
        if scenario_name == "worker-mid-side-effects":
            phase3_kill = _ManagedKill(compose, ["diagnosis-worker"], 1.0)
        elif scenario_name == "comms-kill-mid-draft-and-publish":
            phase3_kill = _ManagedKill(compose, ["comms-agent"], 1.0)
        elif scenario_name == "ops-kill-mid-ticket":
            phase3_kill = _ManagedKill(compose, ["ops-agent"], 1.0)

        phase3_failed = False
        try:

            async def _approve_and_finish(
                t: dict[str, Any],
            ) -> tuple[dict[str, Any], int, int]:
                async with sem:
                    exp_n, exp_t = 0, 0
                    if t["status"]["state"] == "TASK_STATE_INPUT_REQUIRED":
                        exp_n, exp_t = await _approve_task(http, diagnosis_url, t, approver, tokens)
                    final = await _wait_for_states(
                        http,
                        diagnosis_url,
                        t["id"],
                        {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED"},
                        tokens,
                    )
                    return final, exp_n, exp_t

            finished = await asyncio.gather(*(_approve_and_finish(t) for t in waiting_tasks))
        except BaseException:
            phase3_failed = True
            raise
        finally:
            if phase3_kill is not None:
                kills += await phase3_kill.finish(cancel_if_unstarted=phase3_failed)

        completed = 0
        failed = 0
        expected_notices = 0
        expected_tickets = 0
        for ft, exp_n, exp_t in finished:
            expected_notices += exp_n
            expected_tickets += exp_t
            st = ft["status"]["state"]
            if st == "TASK_STATE_COMPLETED":
                report_err = _check_completed_report(ft)
                if report_err is None:
                    completed += 1
                else:
                    failed += 1
                    failures.append(report_err)
            else:
                failed += 1
                failures.append(f"{ft['id']}:{st}")

        notice_keys, ticket_keys = await _psql_keys(compose, prefix)
        try:
            pub, dup_n = verify_unique_keys(notice_keys, expected_count=expected_notices)
        except ValueError as err:
            pub, dup_n = verify_unique_keys(notice_keys)
            failures.append(f"notices:{err}")
        try:
            tkt, dup_t = verify_unique_keys(ticket_keys, expected_count=expected_tickets)
        except ValueError as err:
            tkt, dup_t = verify_unique_keys(ticket_keys)
            failures.append(f"tickets:{err}")

        rec = await _run_reconciler(compose)
        open_wf = await _count_open_workflows(temporal)
        unreconciled = int(rec.get("reconciled_total", 0)) + int(rec.get("still_running", 0))

        return ScenarioChaosResult(
            scenario=scenario_name,
            total=count,
            completed=completed,
            reconciled=0,
            failed=failed,
            published_notices=pub,
            duplicate_notices=dup_n,
            opened_tickets=tkt,
            duplicate_tickets=dup_t,
            open_workflows=open_wf,
            unreconciled_tasks=unreconciled,
            kills_performed=kills,
            durable_draft_replays=durable_replays,
            duration_seconds=round(time.perf_counter() - started, 2),
            failures=tuple(failures[:10]),
            expected_notices=expected_notices,
            expected_tickets=expected_tickets,
        )


def _restore_stack(compose: list[str]) -> None:
    """Best-effort restore of core services if chaos aborts mid-scenario."""
    with contextlib.suppress(subprocess.SubprocessError):
        _compose_run(
            compose,
            ["up", "--detach", "--no-deps", "--wait", "--wait-timeout", "180", *CORE_SERVICES],
        )


async def _run_all(args: argparse.Namespace) -> int:
    env = _load_env_file(args.env_file)
    codec = codec_from_env({**env, **os.environ})
    if codec is None:
        raise SystemExit("MESH_TEMPORAL_CODEC_KEY missing: run make bootstrap")
    temporal = await TemporalClient.connect(
        args.temporal,
        data_converter=DataConverter(payload_codec=codec),
    )
    approver = approve_test.Approver()
    tokens = _TokenCache(args.keycloak_url, env)
    default_compose = (
        "docker compose --env-file docker/versions.env "
        f"--env-file {args.env_file} -f compose.yaml -f compose.local.yaml"
    )
    compose = shlex.split(os.environ.get("MESH_COMPOSE", default_compose))
    run_id = uuid.uuid4().hex[:8]
    selected = tuple(args.scenarios) if args.scenarios else SCENARIO_NAMES
    results: list[ScenarioChaosResult] = []
    aborted = False
    try:
        for name in selected:
            print(
                f"[chaos] running {name} ({args.incidents_per_scenario} incidents)...",
                flush=True,
            )
            res = await _run_scenario(
                name,
                count=args.incidents_per_scenario,
                concurrency=args.concurrency,
                run_id=run_id,
                diagnosis_url=args.diagnosis_url.rstrip("/"),
                comms_url=args.comms_url.rstrip("/"),
                compose=compose,
                temporal=temporal,
                approver=approver,
                tokens=tokens,
            )
            results.append(res)
            verdict = "PASS" if res.passed else "FAIL"
            print(
                f"[chaos] {name}: {res.recovered}/{res.total} recovered "
                f"(completed={res.completed}, reconciled={res.reconciled}, failed={res.failed}), "
                f"notices={res.published_notices}/{res.expected_notices} "
                f"(dup={res.duplicate_notices}), "
                f"tickets={res.opened_tickets}/{res.expected_tickets} "
                f"(dup={res.duplicate_tickets}), "
                f"kills={res.kills_performed}, open_wf={res.open_workflows}, "
                f"duration={res.duration_seconds:.1f}s -> {verdict}",
                flush=True,
            )
    except BaseException:
        aborted = True
        await asyncio.to_thread(_restore_stack, compose)
        raise
    finally:
        if results:
            summary = summarize_chaos(
                results,
                run_id=run_id,
                incidents_per_scenario=args.incidents_per_scenario,
            )
            if args.json_out:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(
                    json.dumps(summary.to_dict(), indent=2) + "\n", encoding="utf-8"
                )
            if args.markdown_out:
                args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
                args.markdown_out.write_text(summary.to_markdown(), encoding="utf-8")
            if not aborted:
                print(
                    f"chaos ({summary.run_id}): "
                    f"{summary.total_completed + summary.total_reconciled}/"
                    f"{summary.total_incidents} recovered "
                    f"({summary.recovery_rate * 100:.1f}%), "
                    f"dup_notices={summary.total_duplicate_notices}, "
                    f"dup_tickets={summary.total_duplicate_tickets}, "
                    f"open_workflows={summary.open_workflows}, "
                    f"kills={summary.total_kills}, "
                    f"durable_draft_replays={summary.total_durable_draft_replays}, "
                    f"duration={summary.total_duration_seconds:.1f}s -> "
                    f"{'PASS' if summary.gates_passed else 'FAIL'}"
                )

    return 0 if summary.gates_passed else 1


def main(argv: list[str] | None = None) -> int:
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="make chaos: 7 failure scenarios x 50 incidents")
    parser.add_argument("--diagnosis-url", default="http://127.0.0.1:18092")
    parser.add_argument("--comms-url", default="http://127.0.0.1:18301")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    parser.add_argument("--temporal", default="127.0.0.1:18090")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--incidents-per-scenario", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--scenario", dest="scenarios", action="append", choices=SCENARIO_NAMES)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.incidents_per_scenario < 1:
        raise SystemExit("--incidents-per-scenario must be >= 1")
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be >= 1")
    return asyncio.run(_run_all(args))


if __name__ == "__main__":
    raise SystemExit(main())
