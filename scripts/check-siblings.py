"""`make siblings-check`: the mesh against rodalies-pulse, legacy-to-ai and pregunta-dades.

Run it after `make up-siblings` (docs/integracion-hermanos.md). It never fails because a sibling
is missing: it first probes the three read-only (GET only) on the host's loopback, and if one is
down, unready or not configured here it prints SKIP and exits 0. Then, against the mesh:

1. mesh-tools answers get_line_status from the live world (source rodalies-pulse) and offers
   and answers P4's list_metrics;
2. ops-agent proposes the fixture's ticket and opens it twice with a TEST approval (as
   `make check` does): one ticket, port legacy-to-ai, which P2's lookup by tenant and external_ref
   returns. This writes ONE synthetic ticket in your P2 tenant (the same one on every run);
3. every P1 incident the intake may send (detected within MESH_RODALIES_MAX_AGE_MINUTES, 720 by
   default) has its workflow in Temporal within two minutes.
"""

import argparse
import asyncio
import importlib.util
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from a2a.client import ClientConfig, create_client
from temporalio.client import Client as TemporalClient
from temporalio.service import RPCError

from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.adapters.rodalies import RodaliesPulse, recent
from a2a_mesh.diagnosis.workflow import workflow_id

ROOT = Path(__file__).resolve().parents[1]
SIBLINGS = ROOT / ".local/siblings"
P1, P2, P4 = "http://127.0.0.1:18085", "http://127.0.0.1:18081", "http://127.0.0.1:18084"
NO_TICKET = "0" * 64


def _ops_helpers() -> Any:
    """scripts/check-ops.py's card, send and approval helpers (a script, not a module)."""
    spec = importlib.util.spec_from_file_location("check_ops", ROOT / "scripts/check-ops.py")
    if spec is None or spec.loader is None:
        raise SystemExit("scripts/check-ops.py is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setting(name: str) -> str:
    """From the environment, else from .env.local (KEY=value lines, as `make bootstrap` writes)."""
    if os.environ.get(name):
        return os.environ[name]
    env_file = ROOT / ".env.local"
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    values = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return values.get(name, "").strip()


def _skip(reason: str) -> int:
    print(f"SKIP siblings-check: {reason}")
    return 0


def _probe(http: httpx.Client, name: str, url: str, **kwargs: Any) -> httpx.Response | str:
    try:
        return http.get(url, **kwargs)
    except httpx.HTTPError:
        where = url.split("/", 3)[2]
        return f"{name} is not reachable at {where} (start it: docs/integracion-hermanos.md)"


def _probes(tenant: str, p2_token: str) -> str | None:
    """None when all three siblings are up and ready, else why siblings-check skips."""
    with httpx.Client(timeout=5, follow_redirects=False) as http:
        p1 = _probe(http, "rodalies-pulse", f"{P1}/health")
        if isinstance(p1, str):
            return p1
        if p1.status_code != 200 or not p1.json().get("warehouse_ready"):
            return "rodalies-pulse is up but its gold warehouse is not ready yet"
        lookup = {"tenant_id": tenant, "external_ref": NO_TICKET}
        p2 = _probe(
            http,
            "legacy-to-ai",
            f"{P2}/internal/v1/support-tickets",
            params=lookup,
            headers={"Authorization": f"Bearer {p2_token}"},
        )
        if isinstance(p2, str):
            return p2
        if p2.status_code != 404:  # no ticket has that reference: 404 means token and route work
            raise SystemExit(
                f"legacy-to-ai answered {p2.status_code} to the lookup: check the token"
            )
        p4 = _probe(http, "pregunta-dades", f"{P4}/health")
        if isinstance(p4, str):
            return p4
        if p4.status_code != 200:
            return f"pregunta-dades answered {p4.status_code} on /health"
    return None


async def _tools(url: str) -> None:
    async with McpToolbox(url).session() as session:
        offered = {spec.name for spec in await session.read_only_tools()}
        status = await session.call("get_line_status", {"line_ids": ["R1"]})
        metrics = await session.call("list_metrics", {})
    if not {"list_metrics", "query_metric"} <= offered:
        raise SystemExit(f"mesh-tools does not offer P4's tools: {sorted(offered)}")
    if not status.ok or status.data.get("source") != "rodalies-pulse":
        raise SystemExit(f"get_line_status is not live: {json.dumps(status.data)[:300]}")
    if not metrics.ok or metrics.data.get("count", 0) < 1:
        raise SystemExit(f"list_metrics failed: {json.dumps(metrics.data)[:300]}")
    print(
        f"mesh-tools: R1 {status.data['lines'][0].get('status')} from rodalies-pulse; "
        f"{metrics.data['count']} P4 metrics"
    )


async def _ticket(url: str, key: Path, approver: Path, tenant: str, p2_token: str) -> None:
    ops = _ops_helpers()
    tokens = ops.token_source(ROOT / ".env.local")
    try:
        card = await ops._verified_card(url, key, tokens)
        card.supported_interfaces[0].url = url
        client = await create_client(card, client_config=ClientConfig(streaming=False))
        try:
            payload = json.loads(ops.FIXTURE.read_text(encoding="utf-8"))
            proposal = ops._artifact(
                await ops._send(client, "propose_ticket", payload, tokens), "propose_ticket"
            )
            request = {
                "action_id": proposal["action_id"],
                "proposal": proposal,
                "approval": ops._approval(approver, proposal),
            }
            first = ops._artifact(
                await ops._send(client, "open_ticket", request, tokens), "open_ticket"
            )
            again = ops._artifact(
                await ops._send(client, "open_ticket", request, tokens), "open_ticket"
            )
        finally:
            await client.close()
    finally:
        await tokens.aclose()
    if first != again or first["port"] != "legacy-to-ai":
        raise SystemExit(f"open_ticket did not reach legacy-to-ai once: {first} then {again}")
    async with httpx.AsyncClient(timeout=10) as http:
        stored = await http.get(
            f"{P2}/internal/v1/support-tickets",
            params={"tenant_id": tenant, "external_ref": first["external_ref"]},
            headers={"Authorization": f"Bearer {p2_token}"},
        )
    if stored.status_code != 200 or stored.json().get("ticket_id") != first["ticket_id"]:
        raise SystemExit(f"legacy-to-ai does not return ticket {first['ticket_id']}")
    print(
        f"ops-agent: ticket {first['ticket_id']} opened once in legacy-to-ai "
        f"({stored.json()['status']}), found by its external_ref"
    )


async def _intake(temporal: str, max_age_minutes: int) -> None:
    p1 = RodaliesPulse(P1)
    try:
        incidents = await asyncio.to_thread(p1.incidents)
    finally:
        p1.close()
    window = recent(incidents, datetime.now(UTC), timedelta(minutes=max_age_minutes))
    ids = [incident["incident_id"] for incident in window][:20]
    if not ids:
        print(f"mesh-intake: rodalies-pulse has no incident from the last {max_age_minutes} min")
        return
    client = await TemporalClient.connect(temporal)
    deadline = time.monotonic() + 120
    for incident_id in ids:
        while True:
            try:
                await client.get_workflow_handle(workflow_id(incident_id)).describe()
                break
            except RPCError:
                if time.monotonic() > deadline:
                    raise SystemExit(f"no workflow for P1 incident {incident_id}") from None
                await asyncio.sleep(2)
    print(f"mesh-intake: {len(ids)} P1 incidents have their workflow ({', '.join(ids)})")


def main() -> int:
    parser = argparse.ArgumentParser(description="make siblings-check")
    parser.add_argument("--tools", default="http://127.0.0.1:18093/mcp")
    parser.add_argument("--ops", default="http://127.0.0.1:18302")
    parser.add_argument("--temporal", default="127.0.0.1:18090")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/ops-agent.pem")
    parser.add_argument("--approver", type=Path, default=ROOT / ".local/keys/approver-test.pem")
    args = parser.parse_args()
    tenant = _setting("MESH_LEGACY_TENANT_ID")
    files = [SIBLINGS / "p2-service-token", SIBLINGS / "p4-token"]
    if not tenant or not all(path.exists() for path in files):
        return _skip(
            "no .local/siblings/ tokens or MESH_LEGACY_TENANT_ID (docs/integracion-hermanos.md)"
        )
    p2_token = files[0].read_text(encoding="ascii").strip()
    reason = _probes(tenant, p2_token)
    if reason is not None:
        return _skip(reason)
    print("siblings: rodalies-pulse, legacy-to-ai and pregunta-dades answer read-only probes")
    asyncio.run(_tools(args.tools))
    asyncio.run(_ticket(args.ops.rstrip("/"), args.key, args.approver, tenant, p2_token))
    asyncio.run(_intake(args.temporal, int(_setting("MESH_RODALIES_MAX_AGE_MINUTES") or "720")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
