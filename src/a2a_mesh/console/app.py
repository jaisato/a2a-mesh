"""FastAPI + Jinja2 + HTMX operator console and public notice board.

Security properties enforced on every response and route:
- Strict CSP (``script-src 'self'``, ``style-src 'self'``, ``frame-ancestors 'none'``),
  ``Referrer-Policy: no-referrer``, ``X-Content-Type-Options: nosniff`` and
  ``Cache-Control: no-store`` on dynamic routes.
- Jinja2 HTML autoescape enabled globally; untrusted incident/notice text is never marked safe.
- Deny-by-default RBAC: ``incident-viewer`` reads, ``incident-approver`` creates & decides, any
  other authenticated user gets 403.
- CSRF synchronizer token checked on every POST before any action runs.
- Final payloads are ALWAYS rebuilt server-side from the fresh ``review-request.v1`` fetched from
  ``diagnosis-agent`` plus validated normalized edits; hidden form fields for payloads/hashes are
  never trusted.
- Public board ``/avisos`` requires no login, renders HTML-escaped notices with no hyperlinks inside
  notice cards and displays the EU AI Act art. 50 disclosure prominently.
"""

import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlencode

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from opentelemetry.trace import SpanKind

from a2a_mesh.console.approvals import (
    ApprovalMinter,
    MintedApproval,
    PayloadEditError,
    build_submission,
    rebuild_payload,
)
from a2a_mesh.console.audit import AuditIntegrityError, AuditStore
from a2a_mesh.console.auth import OidcAuthenticator, OidcError
from a2a_mesh.console.clients import (
    FILTER_STATES,
    CommsBoardClient,
    DiagnosisClient,
    DiagnosisError,
    ReviewSubmitError,
    ScenarioCatalog,
    extract_task_view,
)
from a2a_mesh.console.sessions import (
    OIDC_FLOW_COOKIE,
    ROLE_APPROVER,
    ROLE_VIEWER,
    SESSION_COOKIE,
    ConsoleSession,
    SessionStore,
    sanitize_next_path,
)
from a2a_mesh.console.settings import ConsoleSettings
from a2a_mesh.telemetry.spans import span as trace_span

__all__ = [
    "CSP_POLICY",
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "ConsoleDeps",
    "build_app",
    "build_csp_policy",
]

_PKG_DIR: Final = Path(__file__).resolve().parent
STATIC_DIR: Final = _PKG_DIR / "static"
TEMPLATES_DIR: Final = _PKG_DIR / "templates"


def build_csp_policy(logout_endpoint: str | None = None) -> str:
    """Build strict CSP; include the OIDC RP-initiated logout endpoint in ``form-action``."""
    form_action = f"'self' {logout_endpoint}" if logout_endpoint else "'self'"
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        f"form-action {form_action}; "
        "frame-ancestors 'none'"
    )


CSP_POLICY: Final = build_csp_policy()


@dataclass(slots=True)
class ConsoleDeps:
    settings: ConsoleSettings
    sessions: SessionStore
    audit: AuditStore
    auth: OidcAuthenticator
    minter: ApprovalMinter
    diagnosis: DiagnosisClient
    comms: CommsBoardClient
    scenarios: ScenarioCatalog
    sse_poll_interval: float = 1.5
    sse_max_ticks: int = 200


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"], default=True, default_for_string=True),
    )
    env.globals["ROLE_VIEWER"] = ROLE_VIEWER
    env.globals["ROLE_APPROVER"] = ROLE_APPROVER
    return env


def build_app(deps: ConsoleDeps) -> FastAPI:
    """Wire all routes, static assets and security headers onto a FastAPI instance."""
    app = FastAPI(title="a2a-mesh HITL Console", docs_url=None, redoc_url=None, openapi_url=None)
    jinja = _templates()
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def render(
        template_name: str,
        *,
        status_code: int = 200,
        session: ConsoleSession | None = None,
        **context: Any,
    ) -> HTMLResponse:
        html = jinja.get_template(template_name).render(session=session, **context)
        return HTMLResponse(content=html, status_code=status_code)

    def error_page(
        status_code: int, heading: str, message: str, *, session: ConsoleSession | None = None
    ) -> HTMLResponse:
        return render(
            "error.html",
            status_code=status_code,
            session=session,
            heading=heading,
            message=message,
        )

    csp_policy = build_csp_policy(deps.auth.logout_endpoint)

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp_policy
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def current_session(request: Request) -> ConsoleSession | None:
        return await deps.sessions.get_session(request.cookies.get(SESSION_COOKIE))

    def login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        safe = sanitize_next_path(target)
        return RedirectResponse(url=f"/auth/login?{urlencode({'next': safe})}", status_code=302)

    async def require_viewer(request: Request) -> tuple[ConsoleSession | None, Response | None]:
        session = await current_session(request)
        if session is None:
            return None, login_redirect(request)
        if not session.can_view:
            return None, error_page(
                403,
                "Acceso denegado",
                "Tu cuenta no tiene el rol incident-viewer ni incident-approver.",
                session=session,
            )
        return session, None

    async def require_approver(request: Request) -> tuple[ConsoleSession | None, Response | None]:
        session = await current_session(request)
        if session is None:
            return None, error_page(401, "Sesión requerida", "Inicia sesión antes de continuar.")
        if not session.can_approve:
            return None, error_page(
                403,
                "Acceso denegado",
                "Esta acción requiere el rol incident-approver.",
                session=session,
            )
        return session, None

    async def read_form_and_csrf(
        request: Request, session: ConsoleSession
    ) -> tuple[dict[str, str] | None, Response | None]:
        form = await request.form()
        values = {str(k): str(v) for k, v in form.multi_items()}
        submitted_csrf = values.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not deps.sessions.verify_csrf(session, submitted_csrf):
            return None, error_page(
                403,
                "Token CSRF inválido",
                "La solicitud fue rechazada por falta de token CSRF válido.",
                session=session,
            )
        return values, None

    # ---- Public endpoints (no login) ----

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/.well-known/jwks.json")
    async def jwks() -> JSONResponse:
        return JSONResponse(deps.minter.jwks())

    @app.get("/avisos", response_class=HTMLResponse)
    async def public_notices(request: Request) -> HTMLResponse:
        session = await current_session(request)
        try:
            notices = await deps.comms.latest_notices(limit=50)
            board_error = False
        except (httpx.HTTPError, ValueError):
            notices = []
            board_error = True
        return render("avisos.html", session=session, notices=notices, board_error=board_error)

    # ---- Authentication (OIDC Auth Code + PKCE S256) ----

    @app.get("/auth/login")
    async def auth_login(request: Request) -> Response:
        next_path = sanitize_next_path(request.query_params.get("next"))
        raw_flow_id, flow = await deps.sessions.create_oidc_flow(next_path)
        redirect = RedirectResponse(url=deps.auth.authorization_url(flow), status_code=302)
        redirect.set_cookie(
            OIDC_FLOW_COOKIE,
            raw_flow_id,
            max_age=300,
            path="/auth/callback",
            httponly=True,
            samesite="lax",
            secure=deps.settings.secure_cookies,
        )
        return redirect

    @app.get("/auth/callback")
    async def auth_callback(request: Request) -> Response:
        if request.query_params.get("error"):
            resp = error_page(
                401, "Inicio de sesión cancelado", "El proveedor OIDC rechazó el acceso."
            )
            resp.delete_cookie(OIDC_FLOW_COOKIE, path="/auth/callback")
            return resp
        code = request.query_params.get("code") or ""
        state = request.query_params.get("state") or ""
        flow = await deps.sessions.consume_oidc_flow(request.cookies.get(OIDC_FLOW_COOKIE))
        if flow is None or not state or not secrets.compare_digest(flow.state, state):
            resp = error_page(
                400, "Estado OIDC inválido", "La solicitud de acceso caducó o no coincide."
            )
            resp.delete_cookie(OIDC_FLOW_COOKIE, path="/auth/callback")
            return resp
        try:
            user = await deps.auth.exchange_code(code, flow)
        except OidcError as error:
            resp = error_page(401, "Autenticación rechazada", f"Error OIDC: {error.code}.")
            resp.delete_cookie(OIDC_FLOW_COOKIE, path="/auth/callback")
            return resp
        raw_session, session = await deps.sessions.create_session(
            subject=user.subject,
            username=user.username,
            roles=user.roles,
            id_token_hint=user.id_token,
            replace_token=request.cookies.get(SESSION_COOKIE),
        )
        await deps.audit.append(
            kind="auth_login",
            actor_sub=session.subject,
            details={"username": session.username, "roles": list(session.roles)},
        )
        redirect = RedirectResponse(url=flow.next_path, status_code=303)
        redirect.delete_cookie(OIDC_FLOW_COOKIE, path="/auth/callback")
        redirect.set_cookie(
            SESSION_COOKIE,
            raw_session,
            max_age=deps.settings.session_absolute_seconds,
            path="/",
            httponly=True,
            samesite="lax",
            secure=deps.settings.secure_cookies,
        )
        return redirect

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> Response:
        session = await current_session(request)
        if session is None:
            return RedirectResponse(url="/avisos", status_code=303)
        _, csrf_err = await read_form_and_csrf(request, session)
        if csrf_err is not None:
            return csrf_err
        deleted = await deps.sessions.delete_session(request.cookies.get(SESSION_COOKIE))
        id_hint = deleted.id_token_hint if deleted is not None else None
        await deps.audit.append(
            kind="auth_logout",
            actor_sub=session.subject,
            details={"username": session.username},
        )
        redirect = RedirectResponse(url=deps.auth.logout_url(id_hint), status_code=303)
        redirect.delete_cookie(SESSION_COOKIE, path="/")
        return redirect

    # ---- Authenticated console routes ----

    @app.get("/")
    async def home(request: Request) -> Response:
        session = await current_session(request)
        if session is None:
            return RedirectResponse(url="/auth/login?next=/incidents", status_code=302)
        return RedirectResponse(url="/incidents", status_code=302)

    @app.get("/incidents", response_class=HTMLResponse)
    async def incidents_list(request: Request) -> Response:
        session, err = await require_viewer(request)
        if err is not None or session is None:
            return err or login_redirect(request)
        raw_status = request.query_params.get("status") or ""
        current_status = raw_status if raw_status in FILTER_STATES else ""
        page_token = request.query_params.get("page_token") or None
        diagnosis_error: str | None = None
        tasks_view: list[dict[str, Any]] = []
        next_page_token = ""
        total_size = 0
        try:
            page = await deps.diagnosis.list_tasks(
                status=current_status or None,
                page_size=20,
                page_token=page_token,
                include_artifacts=True,
            )
            tasks_view = [extract_task_view(t) for t in page.tasks]
            next_page_token = page.next_page_token
            total_size = page.total_size
        except DiagnosisError as exc:
            diagnosis_error = str(exc)
        template = (
            "incidents_table.html"
            if request.headers.get("HX-Request") == "true"
            else "incidents.html"
        )
        return render(
            template,
            session=session,
            tasks=tasks_view,
            total_size=total_size,
            next_page_token=next_page_token,
            current_status=current_status,
            diagnosis_error=diagnosis_error,
            scenarios=deps.scenarios.entries(),
        )

    @app.post("/incidents")
    async def create_incident(request: Request) -> Response:
        session, err = await require_approver(request)
        if err is not None or session is None:
            return err or error_page(401, "Sesión requerida", "Inicia sesión.")
        values, csrf_err = await read_form_and_csrf(request, session)
        if csrf_err is not None or values is None:
            return csrf_err or error_page(403, "Token CSRF inválido", "CSRF inválido.")
        scenario_id = values.get("scenario_id", "").strip()
        fresh = values.get("fresh", "") in {"1", "true", "on"}
        try:
            incident = deps.scenarios.build_incident(scenario_id, fresh=fresh)
        except KeyError:
            return error_page(
                400,
                "Escenario desconocido",
                "El escenario seleccionado no existe.",
                session=session,
            )
        with trace_span(
            "console.create_incident",
            kind=SpanKind.SERVER,
            attributes={"observatory.route": "/incidents"},
        ):
            try:
                task = await deps.diagnosis.submit_incident(incident, requested_by=session.username)
            except DiagnosisError as exc:
                return error_page(502, "Error de diagnóstico", str(exc), session=session)
        task_id = str(task.get("id") or "")
        await deps.audit.append(
            kind="incident_submitted",
            actor_sub=session.subject,
            incident_id=str(incident["incident_id"]),
            task_id=task_id,
            result_ref=scenario_id,
            details={"scenario_id": scenario_id, "fresh": fresh},
        )
        return RedirectResponse(url=f"/incidents/{quote(task_id, safe='')}", status_code=303)

    async def record_review_shown(
        session: ConsoleSession, view: dict[str, Any], *, via: str
    ) -> None:
        review = view["review_request"]
        if review is None:
            return
        await deps.audit.append(
            kind="review_shown",
            actor_sub=session.subject,
            incident_id=str(review["incident_id"]),
            task_id=view["id"],
            result_ref=str(review["review_id"]),
            details={
                "stage": review["stage"],
                "action_ids": [a["action_id"] for a in review["actions"]],
                "via": via,
            },
        )

    @app.get("/incidents/{task_id}", response_class=HTMLResponse)
    async def incident_detail(task_id: str, request: Request) -> Response:
        session, err = await require_viewer(request)
        if err is not None or session is None:
            return err or login_redirect(request)
        try:
            task = await deps.diagnosis.get_task(task_id)
        except DiagnosisError as exc:
            return error_page(502, "Error de diagnóstico", str(exc), session=session)
        if task is None:
            return error_page(
                404, "Incidencia no encontrada", "La tarea no existe.", session=session
            )
        view = extract_task_view(task)
        await record_review_shown(session, view, via="detail")
        return render("incident_detail.html", session=session, task=view, error_code=None)

    @app.get("/incidents/{task_id}/panel", response_class=HTMLResponse)
    async def incident_panel(task_id: str, request: Request) -> Response:
        session = await current_session(request)
        if session is None:
            return Response(status_code=401)
        if not session.can_view:
            return error_page(
                403,
                "Acceso denegado",
                "Tu cuenta no tiene el rol incident-viewer ni incident-approver.",
                session=session,
            )
        try:
            task = await deps.diagnosis.get_task(task_id)
        except DiagnosisError as exc:
            return error_page(502, "Error de diagnóstico", str(exc), session=session)
        if task is None:
            return error_page(
                404, "Incidencia no encontrada", "La tarea no existe.", session=session
            )
        view = extract_task_view(task)
        await record_review_shown(session, view, via="panel")
        return render("incident_panel.html", session=session, task=view)

    @app.get("/incidents/{task_id}/events")
    async def incident_events(task_id: str, request: Request) -> Response:
        raw_token = request.cookies.get(SESSION_COOKIE)
        session = await deps.sessions.get_session(raw_token)
        if session is None:
            return Response(status_code=401)
        if not session.can_view:
            return Response(status_code=403)

        async def stream() -> AsyncIterator[str]:
            last_signature: tuple[str, int, str] | None = None
            for tick in range(deps.sse_max_ticks):
                if await request.is_disconnected():
                    break
                if tick > 0 and not await deps.sessions.is_session_active(raw_token):
                    yield "event: done\ndata: session_expired\n\n"
                    break
                try:
                    task = await deps.diagnosis.get_task(task_id)
                except DiagnosisError:
                    yield "event: error\ndata: diagnosis_unavailable\n\n"
                    break
                if task is None:
                    yield "event: done\ndata: not_found\n\n"
                    break
                view = extract_task_view(task)
                signature = (view["state"], view["seq"], view["status_text"])
                if signature != last_signature:
                    last_signature = signature
                    event_name = "done" if view["is_terminal"] else "update"
                    payload = json.dumps(
                        {"state": view["state"], "seq": view["seq"], "status": view["status_text"]}
                    )
                    yield f"event: {event_name}\ndata: {payload}\n\n"
                    if view["is_terminal"]:
                        break
                await asyncio.sleep(deps.sse_poll_interval)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.post("/incidents/{task_id}/review")
    async def submit_review(task_id: str, request: Request) -> Response:
        session, err = await require_approver(request)
        if err is not None or session is None:
            return err or error_page(401, "Sesión requerida", "Inicia sesión.")
        values, csrf_err = await read_form_and_csrf(request, session)
        if csrf_err is not None or values is None:
            return csrf_err or error_page(403, "Token CSRF inválido", "CSRF inválido.")
        try:
            task = await deps.diagnosis.get_task(task_id)
        except DiagnosisError as exc:
            return error_page(502, "Error de diagnóstico", str(exc), session=session)
        if task is None:
            return error_page(
                404, "Incidencia no encontrada", "La tarea no existe.", session=session
            )
        view = extract_task_view(task)
        review = view["review_request"]
        if review is None:
            return render(
                "incident_detail.html",
                status_code=409,
                session=session,
                task=view,
                error_code="review_closed",
            )
        action_id = values.get("action_id", "").strip()
        decision = values.get("decision", "").strip()
        actions = {a["action_id"]: a for a in review["actions"]}
        action = actions.get(action_id)
        if action is None:
            return render(
                "incident_detail.html",
                status_code=400,
                session=session,
                task=view,
                error_code="action_unknown",
            )
        raw_edits: dict[str, Any] = {
            field: values.get(field)
            for field in ("title", "body", "priority", "description")
            if field in values
        }
        try:
            final_payload, final_sha256 = rebuild_payload(action, decision, raw_edits)
        except PayloadEditError:
            await deps.audit.append(
                kind="decision_rejected",
                actor_sub=session.subject,
                incident_id=str(review["incident_id"]),
                task_id=view["id"],
                action_id=action_id,
                result_ref="edit_invalid",
                details={"decision": decision, "review_id": review["review_id"]},
            )
            return render(
                "incident_detail.html",
                status_code=422,
                session=session,
                task=view,
                error_code="edit_invalid",
            )
        minted: MintedApproval | None = None
        if decision != "reject":
            minted = deps.minter.mint(
                review,
                action,
                final_payload,
                subject=session.subject,
                roles=session.roles,
            )
        submission = build_submission(
            review,
            action,
            decision=decision,
            final_payload=final_payload,
            approval=minted,
            comment=values.get("comment"),
        )
        with trace_span(
            "console.submit_review",
            kind=SpanKind.SERVER,
            attributes={"observatory.route": "/incidents/:task_id/review"},
        ):
            try:
                await deps.diagnosis.submit_review(view["id"], view["context_id"], submission)
            except ReviewSubmitError as refused:
                await deps.audit.append(
                    kind="decision_rejected",
                    actor_sub=session.subject,
                    incident_id=str(review["incident_id"]),
                    task_id=view["id"],
                    action_id=action_id,
                    payload_sha256=final_sha256,
                    approval_jti_sha256=minted.jti_sha256 if minted is not None else None,
                    result_ref=refused.code,
                    details={"decision": decision, "review_id": review["review_id"]},
                )
                return render(
                    "incident_detail.html",
                    status_code=422,
                    session=session,
                    task=view,
                    error_code=refused.code,
                )
            except DiagnosisError as exc:
                await deps.audit.append(
                    kind="decision_rejected",
                    actor_sub=session.subject,
                    incident_id=str(review["incident_id"]),
                    task_id=view["id"],
                    action_id=action_id,
                    payload_sha256=final_sha256,
                    approval_jti_sha256=minted.jti_sha256 if minted is not None else None,
                    result_ref="diagnosis_unavailable",
                    details={"decision": decision, "review_id": review["review_id"]},
                )
                return error_page(502, "Error de diagnóstico", str(exc), session=session)

        await deps.audit.append(
            kind="decision_submitted",
            actor_sub=session.subject,
            incident_id=str(review["incident_id"]),
            task_id=view["id"],
            action_id=action_id,
            payload_sha256=final_sha256,
            approval_jti_sha256=minted.jti_sha256 if minted is not None else None,
            result_ref=str(review["review_id"]),
            details={
                "decision": decision,
                "skill": action["skill"],
                "agent": action["agent"],
            },
        )
        return RedirectResponse(url=f"/incidents/{quote(view['id'], safe='')}", status_code=303)

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_log(request: Request) -> Response:
        session, err = await require_viewer(request)
        if err is not None or session is None:
            return err or login_redirect(request)
        chain_error: str | None = None
        report = None
        try:
            report = await deps.audit.verify_chain()
        except AuditIntegrityError as exc:
            chain_error = str(exc)
        events = await deps.audit.list_recent(limit=100)
        return render(
            "audit.html",
            session=session,
            report=report,
            chain_error=chain_error,
            events=events,
        )

    return app
