"""End-to-end ASGI tests for the operator console: OIDC, RBAC, CSRF, CSP, review, SSE, /avisos."""

import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from a2a_mesh.console.app import ConsoleDeps, build_app, build_csp_policy
from a2a_mesh.console.approvals import ApprovalMinter
from a2a_mesh.console.audit import AuditStore
from a2a_mesh.console.auth import OidcAuthenticator
from a2a_mesh.console.clients import CommsBoardClient, DiagnosisClient, ScenarioCatalog
from a2a_mesh.console.migrations import apply_migrations, database_engine
from a2a_mesh.console.server import build_runtime
from a2a_mesh.console.sessions import ROLE_APPROVER, ROLE_VIEWER, SESSION_COOKIE, SessionStore
from a2a_mesh.console.settings import ConsoleSettings
from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.security import generate_private_key_pem
from a2a_mesh.security.approvals import Binding, parse_jwks, verify_approval
from tests.unit.console.test_auth import FakeKeycloak

ROOT = Path(__file__).resolve().parents[3]


def _notice_draft(
    notice_id: str = "ntc-r1-ca",
    lang: str = "ca",
    title: str = "Incidència a la R1",
    body: str = "Demores a la línia R1 per incidència tècnica.",
) -> dict[str, Any]:
    return {
        "notice_id": notice_id,
        "incident_id": "AVISO_525812:console-1234",
        "action_id": "act-notice-1",
        "language": lang,
        "title": title,
        "body": body,
        "lines": ["R1"],
        "channels": ["web", "app"],
        "ai_disclosure": {"generated": True, "text": "Avís generat amb IA (Reglament UE)."},
        "generated_by": {"agent": "comms-agent", "model": "fake-llm"},
    }


def _ticket_proposal() -> dict[str, Any]:
    return {
        "proposal_id": "tkp-r1-1",
        "incident_id": "AVISO_525812:console-1234",
        "action_id": "act-ticket-1",
        "dedupe_key": canonical_sha256(
            {"incident_id": "AVISO_525812:console-1234", "category": "infrastructure"}
        ),
        "category": "infrastructure",
        "priority": "P2",
        "title": "Incidencia R1",
        "description": "Incidencia en infraestructura R1.",
        "affected_lines": ["R1"],
    }


def _waiting_task(task_id: str = "task-1") -> dict[str, Any]:
    draft = _notice_draft()
    proposal = _ticket_proposal()
    review = {
        "review_id": "rev-abc123-def456",
        "incident_id": "AVISO_525812:console-1234",
        "stage": "pending",
        "opened_at": "2026-11-21T10:00:00Z",
        "remind_at": "2026-11-21T10:15:00Z",
        "escalate_at": "2026-11-21T10:45:00Z",
        "deadline": "2026-11-21T13:00:00Z",
        "actions": [
            {
                "action_id": "act-notice-1-ca",
                "skill": "publish_notice",
                "agent": "comms-agent",
                "payload": draft,
                "payload_sha256": canonical_sha256(draft),
            },
            {
                "action_id": "act-ticket-1",
                "skill": "open_ticket",
                "agent": "ops-agent",
                "payload": proposal,
                "payload_sha256": canonical_sha256(proposal),
            },
        ],
    }
    return {
        "id": task_id,
        "contextId": "ctx-1",
        "status": {
            "state": "TASK_STATE_INPUT_REQUIRED",
            "timestamp": "2026-11-21T10:00:00Z",
            "message": {"parts": [{"text": "awaiting human review"}]},
        },
        "metadata": {"mesh.seq": 5, "mesh.workflow_id": "incident-abc123"},
        "history": [
            {
                "parts": [
                    {
                        "data": {
                            "requested_by": "approver",
                            "incident": {
                                "incident_id": "AVISO_525812:console-1234",
                                "source": "renfe-gtfs-rt",
                                "detected_at": "2026-11-12T17:32:00Z",
                                "lines": ["R1"],
                                "cause": "UNKNOWN_CAUSE",
                                "effect": "UNKNOWN_EFFECT",
                                "severity": "WARNING",
                                "description": {
                                    "es": "Alerta con <script>alert('xss')</script> en R1"
                                },
                            },
                        }
                    }
                ]
            }
        ],
        "artifacts": [
            {
                "metadata": {"mesh.contract": "diagnosis.v1"},
                "parts": [
                    {
                        "data": {
                            "incident_id": "AVISO_525812:console-1234",
                            "probable_cause": "infrastructure",
                            "confidence": 0.9,
                            "summary": "Fallo en señalización <img src=x onerror=alert(1)>",
                        }
                    }
                ],
            },
            {
                "metadata": {"mesh.contract": "action-plan.v1"},
                "parts": [
                    {
                        "data": {
                            "actions": [
                                {
                                    "action_id": "act-notice-1",
                                    "skill": "draft_notice",
                                    "priority": "high",
                                    "rationale": "Informar viajeros",
                                }
                            ]
                        }
                    }
                ],
            },
            {"metadata": {"mesh.contract": "notice-draft.v1"}, "parts": [{"data": draft}]},
            {"metadata": {"mesh.contract": "ticket-proposal.v1"}, "parts": [{"data": proposal}]},
            {"metadata": {"mesh.contract": "review-request.v1"}, "parts": [{"data": review}]},
        ],
    }


class FakeDiagnosisBackend:
    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {"task-1": _waiting_task("task-1")}
        self.submissions: list[dict[str, Any]] = []
        self.started_incidents: list[dict[str, Any]] = []
        self.refuse_review_code: str | None = None
        self.fail_rpc = False
        self.seen_versions: list[str | None] = []
        self.seen_traceparents: list[str | None] = []
        self.poll_steps: list[dict[str, Any]] = []

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.seen_versions.append(request.headers.get("A2A-Version"))
            self.seen_traceparents.append(request.headers.get("traceparent"))
            if self.fail_rpc:
                return httpx.Response(503)
            body = request.read()
            import json

            rpc = json.loads(body)
            method = rpc["method"]
            params = rpc.get("params", {})
            if method == "ListTasks":
                items = list(self.tasks.values())
                if "status" in params:
                    items = [t for t in items if t["status"]["state"] == params["status"]]
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": rpc["id"],
                        "result": {
                            "tasks": items,
                            "nextPageToken": "",
                            "totalSize": len(items),
                            "pageSize": params.get("pageSize", 20),
                        },
                    },
                )
            if method == "GetTask":
                if self.poll_steps:
                    step_task = self.poll_steps.pop(0)
                    return httpx.Response(
                        200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": step_task}
                    )
                task = self.tasks.get(params["id"])
                if task is None:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": rpc["id"],
                            "error": {"code": -32001, "message": "task not found"},
                        },
                    )
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": task})
            if method == "SendMessage":
                msg = params["message"]
                data = msg["parts"][0]["data"]
                if "review_id" in data:
                    if self.refuse_review_code:
                        return httpx.Response(
                            200,
                            json={
                                "jsonrpc": "2.0",
                                "id": rpc["id"],
                                "error": {"code": -32602, "message": self.refuse_review_code},
                            },
                        )
                    self.submissions.append(data)
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": rpc["id"],
                            "result": {"task": self.tasks[msg["taskId"]]},
                        },
                    )
                self.started_incidents.append(data)
                new_id = f"task-{len(self.tasks) + 1}"
                created = {
                    "id": new_id,
                    "contextId": f"ctx-{new_id}",
                    "status": {"state": "TASK_STATE_WORKING", "timestamp": "2026-11-21T10:05:00Z"},
                    "metadata": {"mesh.seq": 0, "mesh.workflow_id": "incident-new"},
                    "history": [{"parts": [{"data": data}]}],
                    "artifacts": [],
                }
                self.tasks[new_id] = created
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"task": created}},
                )
            return httpx.Response(404)

        return httpx.MockTransport(handler)


class FakeCommsBoard:
    def __init__(self) -> None:
        self.fail = False
        self.notices: list[dict[str, Any]] = [
            {
                "notice_id": "ntc-pub-1",
                "incident_id": "AVISO_525812",
                "language": "ca",
                "title": "R1 <script>evil()</script>",
                "body": "Servei afectat. Visita http://evil.example <a href='http://x'>clic</a>",
                "lines": ["R1"],
                "channels": ["web"],
                "ai_disclosure": {"generated": True, "text": "Avís generat amb IA (Art. 50)."},
                "published_at": "2026-11-21T10:10:00Z",
            }
        ]

    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            if self.fail:
                return httpx.Response(503)
            return httpx.Response(200, json={"notices": self.notices})

        return httpx.MockTransport(handler)


async def _make_env(
    tmp_path: Path,
) -> tuple[Any, ConsoleDeps, FakeKeycloak, FakeDiagnosisBackend, FakeCommsBoard, Any]:
    key_path = tmp_path / "console-approver.pem"
    key_path.write_bytes(generate_private_key_pem())
    settings = ConsoleSettings.from_env(
        {
            "MESH_ENV": "test",
            "MESH_CONSOLE_PUBLIC_URL": "http://127.0.0.1:18087",
            "MESH_OIDC_ISSUER": "http://127.0.0.1:18089/realms/mesh",
            "MESH_OIDC_INTERNAL_URL": "http://keycloak:8080/realms/mesh",
            "MESH_OIDC_CLIENT_SECRET": "client-secret",
            "MESH_APPROVAL_SIGNING_KEY_PATH": str(key_path),
            "MESH_CONSOLE_DB_URL": f"sqlite+aiosqlite:///{tmp_path}/console.db",
            "MESH_SCENARIOS_DIR": str(ROOT / "evals" / "scenarios"),
        }
    )
    engine = database_engine(settings.db_url)
    await apply_migrations(engine)
    kc = FakeKeycloak()
    diag = FakeDiagnosisBackend()
    comms = FakeCommsBoard()
    deps = ConsoleDeps(
        settings=settings,
        sessions=SessionStore(engine),
        audit=AuditStore(engine),
        auth=OidcAuthenticator(settings, transport=kc.transport()),
        minter=ApprovalMinter.from_path(key_path),
        diagnosis=DiagnosisClient(settings.diagnosis_url, transport=diag.transport()),
        comms=CommsBoardClient(settings.comms_url, transport=comms.transport()),
        scenarios=ScenarioCatalog.load(settings.scenarios_dir),
        sse_poll_interval=0.01,
        sse_max_ticks=5,
    )
    return build_app(deps), deps, kc, diag, comms, engine


async def _login(
    client: httpx.AsyncClient,
    kc: FakeKeycloak,
    *,
    sub: str = "kc-approver-1",
    username: str = "approver",
    roles: list[str] | None = None,
    next_path: str = "/incidents",
) -> str:
    resp = await client.get(f"/auth/login?next={next_path}")
    assert resp.status_code == 302
    qs = parse_qs(urlparse(resp.headers["location"]).query)
    kc.next_token_response = kc.make_tokens(
        nonce=qs["nonce"][0],
        sub=sub,
        username=username,
        roles=[ROLE_APPROVER, ROLE_VIEWER] if roles is None else roles,
    )
    cb = await client.get(f"/auth/callback?code=code-1&state={qs['state'][0]}")
    assert cb.status_code == 303
    assert cb.headers["location"] == next_path
    return client.cookies[SESSION_COOKIE]


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match is not None, "csrf_token hidden input missing"
    return match.group(1)


EXPECTED_CSP = build_csp_policy("http://127.0.0.1:18089/realms/mesh/protocol/openid-connect/logout")


def _assert_security_headers(response: httpx.Response) -> None:
    assert response.headers["content-security-policy"] == EXPECTED_CSP
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "<script>" not in response.text
    assert "<style" not in response.text
    assert 'style="' not in response.text
    if "<head>" in response.text:
        assert '"includeIndicatorStyles":false' in response.text
        assert '"allowEval":false' in response.text
        assert '"allowScriptTags":false' in response.text


@pytest.mark.anyio
async def test_public_endpoints_csp_jwks_and_avisos_escaping(tmp_path: Path) -> None:
    app, deps, _, _, comms, engine = await _make_env(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as client:
            health = await client.get("/healthz")
            assert health.json() == {"status": "ok"}

            jwks_resp = await client.get("/.well-known/jwks.json")
            assert jwks_resp.status_code == 200
            assert deps.minter.kid in parse_jwks(jwks_resp.json())

            static_htmx = await client.get("/static/htmx.min.js")
            assert static_htmx.status_code == 200
            assert len(static_htmx.content) == 52182

            board = await client.get("/avisos")
            assert board.status_code == 200
            _assert_security_headers(board)
            assert "<script>evil()</script>" not in board.text
            assert "&lt;script&gt;evil()&lt;/script&gt;" in board.text
            assert "<a href='http://x'>" not in board.text
            assert "Avís generat amb IA (Art. 50)." in board.text
            # Notice cards must contain zero anchor links
            article = re.search(r"<article.*?</article>", board.text, re.DOTALL)
            assert article is not None
            assert "<a " not in article.group(0)

            comms.fail = True
            err_board = await client.get("/avisos")
            assert err_board.status_code == 200
            assert "No se pudo consultar el tablón" in err_board.text
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()


@pytest.mark.anyio
async def test_full_approver_flow_edit_approve_reject_and_audit_chain(tmp_path: Path) -> None:
    app, deps, kc, diag, _, engine = await _make_env(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as client:
            # Unauthenticated gets redirected to login
            home = await client.get("/")
            assert home.status_code == 302
            assert "/auth/login" in home.headers["location"]

            # Login rotates session on second login
            cookie1 = await _login(client, kc)
            cookie2 = await _login(client, kc)
            assert cookie2 != cookie1

            # List incidents & create from scenario
            inc_page = await client.get("/incidents?status=input-required")
            assert inc_page.status_code == 200
            _assert_security_headers(inc_page)
            assert "task-1" in inc_page.text
            csrf = _extract_csrf(inc_page.text)

            # HTMX fragment returns table only
            hx = await client.get("/incidents", headers={"HX-Request": "true"})
            assert hx.status_code == 200
            assert "<html" not in hx.text

            created = await client.post(
                "/incidents",
                data={"csrf_token": csrf, "scenario_id": "renfe-r1-infrastructure", "fresh": "1"},
            )
            assert created.status_code == 303
            assert created.headers["location"] == "/incidents/task-2"
            assert diag.started_incidents[0]["incident"]["incident_id"].startswith(
                "AVISO_525812:console-"
            )

            # Detail page escapes untrusted incident text & logs review_shown
            detail = await client.get("/incidents/task-1")
            assert detail.status_code == 200
            _assert_security_headers(detail)
            assert "<script>alert('xss')</script>" not in detail.text
            assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in detail.text
            assert "<img src=x onerror=alert(1)>" not in detail.text

            # Submit EDIT for notice (attempting to tamper with protected fields via form!)
            edit_resp = await client.post(
                "/incidents/task-1/review",
                data={
                    "csrf_token": csrf,
                    "action_id": "act-notice-1-ca",
                    "decision": "edit",
                    "title": "R1: Servei restablert (editat)",
                    "body": "Línia R1: circulació restablerta amb retards.",
                    "notice_id": "ntc-tampered",
                    "payload_sha256": "0" * 64,
                    "comment": "Editat per l'operador",
                },
            )
            assert edit_resp.status_code == 303
            sub_edit = diag.submissions[-1]
            validate("review-submission.v1", sub_edit)
            edited_payload = sub_edit["decisions"][0]["review"]["edited_payload"]
            assert edited_payload["notice_id"] == "ntc-r1-ca"  # server-side rebuild ignored tamper!
            assert edited_payload["title"] == "R1: Servei restablert (editat)"
            # Verify the minted console approval with the shared verifier
            claims = verify_approval(
                sub_edit["decisions"][0]["approval"],
                Binding(
                    "publish_notice",
                    "act-notice-1-ca",
                    "AVISO_525812:console-1234",
                    canonical_sha256(edited_payload),
                ),
                keys=parse_jwks(deps.minter.jwks()),
                audience="comms-agent",
                now=float(__import__("time").time()),
            )
            assert claims["iss"] == "mesh-console"
            assert claims["sub"] == "kc-approver-1"

            # Submit REJECT for ticket
            rej_resp = await client.post(
                "/incidents/task-1/review",
                data={
                    "csrf_token": csrf,
                    "action_id": "act-ticket-1",
                    "decision": "reject",
                    "comment": "No hace falta ticket",
                },
            )
            assert rej_resp.status_code == 303
            sub_rej = diag.submissions[-1]
            assert sub_rej["decisions"][0]["review"]["decision"] == "reject"
            assert "approval" not in sub_rej["decisions"][0]

            # Validator rejection surfaces reason code & logs decision_rejected
            diag.refuse_review_code = "review_stale"
            refused = await client.post(
                "/incidents/task-1/review",
                data={"csrf_token": csrf, "action_id": "act-notice-1-ca", "decision": "approve"},
            )
            assert refused.status_code == 422
            assert "review_stale" in refused.text
            diag.refuse_review_code = None

            # Invalid edit (empty title) returns 422 and logs decision_rejected
            bad_edit = await client.post(
                "/incidents/task-1/review",
                data={
                    "csrf_token": csrf,
                    "action_id": "act-notice-1-ca",
                    "decision": "edit",
                    "title": "   ",
                },
            )
            assert bad_edit.status_code == 422
            assert "edit_invalid" in bad_edit.text

            # Audit page & cryptographic chain verification
            audit_page = await client.get("/audit")
            assert audit_page.status_code == 200
            assert "Cadena válida" in audit_page.text
            report = await deps.audit.verify_chain()
            kinds = [e.kind for e in await deps.audit.list_all()]
            assert report.count >= 6
            assert "auth_login" in kinds
            assert "incident_submitted" in kinds
            assert "review_shown" in kinds
            assert "decision_submitted" in kinds
            assert "decision_rejected" in kinds
            # Every RPC call to diagnosis-agent carried A2A-Version: 1.0
            assert set(diag.seen_versions) == {"1.0"}

            # RP-initiated logout destroys session
            logout = await client.post("/auth/logout", data={"csrf_token": csrf})
            assert logout.status_code == 303
            assert "/protocol/openid-connect/logout" in logout.headers["location"]
            after_logout = await client.get("/incidents")
            assert after_logout.status_code == 302
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()


@pytest.mark.anyio
async def test_rbac_deny_by_default_csrf_refusal_and_sse_stream(tmp_path: Path) -> None:
    app, deps, kc, diag, _, engine = await _make_env(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as client:
            # User with NO realm roles gets 403 everywhere authenticated
            await _login(client, kc, sub="kc-norole", username="nobody", roles=[])
            assert (await client.get("/incidents")).status_code == 403
            assert (await client.get("/incidents/task-1")).status_code == 403
            assert (await client.get("/incidents/task-1/panel")).status_code == 403
            assert (await client.get("/incidents/task-1/events")).status_code == 403
            assert (await client.get("/audit")).status_code == 403

            # Viewer can read, gets 403 on create & review
            await _login(client, kc, sub="kc-viewer", username="viewer", roles=[ROLE_VIEWER])
            v_detail = await client.get("/incidents/task-1")
            assert v_detail.status_code == 200
            assert "solo lectura" in v_detail.text
            v_csrf = _extract_csrf(v_detail.text)
            assert (
                await client.post(
                    "/incidents",
                    data={"csrf_token": v_csrf, "scenario_id": "renfe-r1-infrastructure"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/incidents/task-1/review",
                    data={"csrf_token": v_csrf, "action_id": "act-ticket-1", "decision": "reject"},
                )
            ).status_code == 403

            # SSE stream polls GetTask until terminal state
            diag.poll_steps = [
                {
                    "id": "task-sse",
                    "contextId": "ctx",
                    "status": {
                        "state": "TASK_STATE_WORKING",
                        "message": {"parts": [{"text": "diagnose"}]},
                    },
                    "metadata": {"mesh.seq": 1},
                    "artifacts": [],
                },
                {
                    "id": "task-sse",
                    "contextId": "ctx",
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "metadata": {"mesh.seq": 2},
                    "artifacts": [],
                },
            ]
            sse = await client.get("/incidents/task-sse/events")
            assert sse.status_code == 200
            assert "text/event-stream" in sse.headers["content-type"]
            assert "event: update" in sse.text
            assert "event: done" in sse.text

            # Approver without CSRF gets 403 on review, incident creation and logout
            await _login(client, kc, sub="kc-app", username="approver", roles=[ROLE_APPROVER])
            assert (
                await client.post(
                    "/incidents/task-1/review",
                    data={"action_id": "act-ticket-1", "decision": "reject"},
                )
            ).status_code == 403
            assert (
                await client.post("/incidents", data={"scenario_id": "renfe-r1-infrastructure"})
            ).status_code == 403
            assert (await client.post("/auth/logout")).status_code == 403

            # Auth callback edge cases: error query, bad state, failed exchange
            assert (await client.get("/auth/callback?error=access_denied")).status_code == 401
            assert (await client.get("/auth/callback?code=x&state=bad")).status_code == 400
            kc.fail_token = True
            login_resp = await client.get("/auth/login")
            st = parse_qs(urlparse(login_resp.headers["location"]).query)["state"][0]
            assert (await client.get(f"/auth/callback?code=x&state={st}")).status_code == 401
            kc.fail_token = False

            # Unknown task returns 404; panel logs review_shown with via="panel"
            assert (await client.get("/incidents/no-such-task")).status_code == 404
            assert (await client.get("/incidents/no-such-task/panel")).status_code == 404
            before_panel = len(await deps.audit.list_all())
            assert (await client.get("/incidents/task-1/panel")).status_code == 200
            after_panel = await deps.audit.list_all()
            assert len(after_panel) == before_panel + 1
            assert after_panel[-1].kind == "review_shown"
            assert after_panel[-1].details["via"] == "panel"

            # SSE stream stops when session is revoked mid-stream
            revoked_cookie = client.cookies[SESSION_COOKIE]
            diag.poll_steps = [
                {
                    "id": "task-sse-revoke",
                    "contextId": "ctx",
                    "status": {"state": "TASK_STATE_WORKING"},
                    "metadata": {"mesh.seq": 1},
                    "artifacts": [],
                },
            ]
            orig_is_active = deps.sessions.is_session_active

            async def _revoke_on_second_tick(raw_token: str | None) -> bool:
                await deps.sessions.delete_session(revoked_cookie)
                return await orig_is_active(raw_token)

            deps.sessions.is_session_active = _revoke_on_second_tick  # type: ignore[method-assign]
            sse_revoked = await client.get("/incidents/task-sse-revoke/events")
            assert "event: done\ndata: session_expired" in sse_revoked.text
            deps.sessions.is_session_active = orig_is_active  # type: ignore[method-assign]
            # Re-login as approver after revocation test
            await _login(client, kc, sub="kc-app", username="approver", roles=[ROLE_APPROVER])

            # Unknown scenario -> 400; closed review -> 409; unknown action -> 400
            a_csrf = _extract_csrf((await client.get("/incidents")).text)
            assert (
                await client.post(
                    "/incidents", data={"csrf_token": a_csrf, "scenario_id": "nonexistent"}
                )
            ).status_code == 400
            assert (
                await client.post(
                    "/incidents/task-1/review",
                    data={"csrf_token": a_csrf, "action_id": "unknown", "decision": "approve"},
                )
            ).status_code == 400
            diag.tasks["task-done"] = {
                "id": "task-done",
                "contextId": "ctx-done",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "metadata": {"mesh.seq": 9},
                "artifacts": [
                    {
                        "metadata": {"mesh.contract": "published-notice.v1"},
                        "parts": [
                            {
                                "data": {
                                    "notice_id": "ntc-1",
                                    "language": "ca",
                                    "published_at": "2026-11-21T10:12:00Z",
                                }
                            }
                        ],
                    },
                    {
                        "metadata": {"mesh.contract": "ticket-ref.v1"},
                        "parts": [
                            {"data": {"ticket_id": "T-1", "status": "open", "port": "postgres"}}
                        ],
                    },
                    {
                        "metadata": {"mesh.contract": "incident-report.v2"},
                        "parts": [
                            {
                                "data": {
                                    "incident_id": "AVISO_DONE",
                                    "outcome": "completed",
                                    "llm_calls": 4,
                                    "steps": ["gather_context", "diagnose", "review", "report"],
                                    "review": {
                                        "decisions": [
                                            {
                                                "action_id": "a1",
                                                "skill": "publish_notice",
                                                "decision": "approve",
                                                "status": "published",
                                                "approver": "kc-app",
                                            }
                                        ]
                                    },
                                }
                            }
                        ],
                    },
                ],
            }
            done_detail = await client.get("/incidents/task-done")
            assert done_detail.status_code == 200
            assert "ntc-1" in done_detail.text
            assert "T-1" in done_detail.text
            assert (
                await client.post(
                    "/incidents/task-done/review",
                    data={"csrf_token": a_csrf, "action_id": "a1", "decision": "approve"},
                )
            ).status_code == 409
            assert (
                await client.post(
                    "/incidents/no-such-task/review",
                    data={"csrf_token": a_csrf, "action_id": "a1", "decision": "approve"},
                )
            ).status_code == 404

            # Diagnosis backend failure surfaces 502 / SSE error / list error gracefully
            # Submit failure after approval minting still logs decision_rejected with jti hash!
            diag.fail_rpc = False
            orig_submit = deps.diagnosis.submit_review

            async def _fail_submit(*_a: Any, **_kw: Any) -> dict[str, Any]:
                from a2a_mesh.console.clients import DiagnosisError

                raise DiagnosisError("diagnosis unreachable")

            deps.diagnosis.submit_review = _fail_submit  # type: ignore[method-assign]
            before_502 = len(await deps.audit.list_all())
            assert (
                await client.post(
                    "/incidents/task-1/review",
                    data={"csrf_token": a_csrf, "action_id": "act-ticket-1", "decision": "approve"},
                )
            ).status_code == 502
            after_502 = await deps.audit.list_all()
            assert len(after_502) == before_502 + 1
            assert after_502[-1].kind == "decision_rejected"
            assert after_502[-1].result_ref == "diagnosis_unavailable"
            assert after_502[-1].approval_jti_sha256 is not None
            deps.diagnosis.submit_review = orig_submit  # type: ignore[method-assign]

            diag.fail_rpc = True
            assert (await client.get("/incidents")).status_code == 200
            assert (await client.get("/incidents/task-1")).status_code == 502
            assert (await client.get("/incidents/task-1/panel")).status_code == 502
            assert (
                await client.post(
                    "/incidents",
                    data={"csrf_token": a_csrf, "scenario_id": "renfe-r1-infrastructure"},
                )
            ).status_code == 502
            assert (
                await client.post(
                    "/incidents/task-1/review",
                    data={"csrf_token": a_csrf, "action_id": "act-ticket-1", "decision": "reject"},
                )
            ).status_code == 502
            sse_err = await client.get("/incidents/task-1/events")
            assert "event: error" in sse_err.text
            diag.fail_rpc = False

            # Authenticated GET / redirects to /incidents
            home_authed = await client.get("/")
            assert home_authed.status_code == 302
            assert home_authed.headers["location"] == "/incidents"

        # Fresh unauthenticated client: POST returns 401, SSE returns 401, logout redirects /avisos
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as anon:
            assert (await anon.post("/incidents")).status_code == 401
            assert (await anon.post("/incidents/task-1/review")).status_code == 401
            assert (await anon.get("/incidents/task-1/panel")).status_code == 401
            assert (await anon.get("/incidents/task-1/events")).status_code == 401
            anon_logout = await anon.post("/auth/logout")
            assert anon_logout.status_code == 303
            assert anon_logout.headers["location"] == "/avisos"
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()


@pytest.mark.anyio
async def test_build_runtime_wires_from_settings_and_applies_migrations(tmp_path: Path) -> None:
    key_path = tmp_path / "console-approver.pem"
    key_path.write_bytes(generate_private_key_pem())
    settings = ConsoleSettings.from_env(
        {
            "MESH_ENV": "test",
            "MESH_CONSOLE_PUBLIC_URL": "http://127.0.0.1:18087",
            "MESH_OIDC_ISSUER": "http://127.0.0.1:18089/realms/mesh",
            "MESH_OIDC_CLIENT_SECRET": "secret",
            "MESH_APPROVAL_SIGNING_KEY_PATH": str(key_path),
            "MESH_CONSOLE_DB_URL": f"sqlite+aiosqlite:///{tmp_path}/rt.db",
            "MESH_SCENARIOS_DIR": str(ROOT / "evals" / "scenarios"),
        }
    )
    app, engine, deps = await build_runtime(settings)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as client:
            resp = await client.get("/healthz")
            assert resp.json() == {"status": "ok"}
        assert len(deps.scenarios.entries()) == 40
        report = await deps.audit.verify_chain()
        assert report.count == 0
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()


@pytest.mark.anyio
async def test_console_propagates_w3c_traceparent_and_leaks_no_tokens(
    tmp_path: Path, telemetry: Any
) -> None:
    from tests.support.telemetry import dump

    app, deps, kc, diag, _, engine = await _make_env(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18087"
        ) as client:
            await _login(client, kc)
            page = await client.get("/incidents")
            csrf = _extract_csrf(page.text)
            created = await client.post(
                "/incidents",
                data={"csrf_token": csrf, "scenario_id": "renfe-r1-infrastructure", "fresh": "1"},
            )
            assert created.status_code == 303
            reviewed = await client.post(
                "/incidents/task-1/review",
                data={
                    "csrf_token": csrf,
                    "action_id": "act-notice-1-ca",
                    "decision": "approve",
                    "comment": "CANARY-CONSOLE-COMMENT 12345678Z",
                },
            )
            assert reviewed.status_code == 303
        spans = telemetry.exported.get_finished_spans()
        by_name = {s.name: s for s in spans}
        assert "console.create_incident" in by_name
        assert "console.submit_review" in by_name
        assert dict(by_name["console.create_incident"].attributes or {})["observatory.route"] == (
            "/incidents"
        )
        assert dict(by_name["console.submit_review"].attributes or {})["observatory.route"] == (
            "/incidents/:task_id/review"
        )
        traceparents = [tp for tp in diag.seen_traceparents if tp is not None]
        assert len(traceparents) >= 2
        create_tid = f"{by_name['console.create_incident'].context.trace_id:032x}"
        review_tid = f"{by_name['console.submit_review'].context.trace_id:032x}"
        assert any(create_tid in tp for tp in traceparents)
        assert any(review_tid in tp for tp in traceparents)
        approval_token = diag.submissions[-1]["decisions"][0]["approval"]
        dumped = dump(spans)
        for secret in (
            csrf,
            approval_token,
            approval_token.split(".")[2],
            "CANARY-CONSOLE-COMMENT",
            "12345678Z",
        ):
            assert secret not in dumped
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()
