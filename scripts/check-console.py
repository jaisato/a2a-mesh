#!/usr/bin/env python3
"""`make check-console`: end-to-end check of the HITL console, Keycloak OIDC and audit chain.

Runs on the host against the loopback ports of `make up` + `make keycloak-users` (honoring
``MESH_CONSOLE_PORT`` and ``MESH_KEYCLOAK_PORT``, defaulting to 18087 and 18089):

1. Verifies ``console``'s ``/.well-known/jwks.json`` matches ``.local/keys/console-approver.pem``
   (RFC 7638 thumbprint, no ``mesh_test_only``) and checks strict CSP headers on ``/avisos``.
2. Performs a real browser-less OIDC Authorization Code + PKCE S256 login as ``approver`` by
   following the Keycloak login HTML form (never direct access grants).
3. Verifies a CSRF-less POST is refused with 403.
4. Creates a fresh incident from ``renfe-r1-infrastructure``, polls until ``input-required``,
   loads the review page (logging ``review_shown``), verifies a CSRF-less review POST gets 403,
   then approves one notice, edits one notice, and rejects the ticket proposal.
5. Waits for completion and asserts:
   - the edited notice (and approved notice) appear on public ``/avisos`` without login, with
     AI disclosure visible and zero hyperlinks inside notice cards,
   - no ticket was opened,
   - a ``viewer`` session (logged in through Keycloak) gets 200 on read and 403 on decide,
   - the audit chain verifies (via ``/audit`` and ``mesh-audit-verify``) and holds the expected
     ``review_shown`` and ``decision_submitted`` events for the incident,
   - RP-initiated logout invalidates the session.
"""

import argparse
import html
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from a2a_mesh.security import load_private_key, public_jwk
from a2a_mesh.security.approvals import is_test_only, parse_jwks

ROOT = Path(__file__).resolve().parent.parent
VERSION = {"A2A-Version": "1.0"}


class FormParser(HTMLParser):
    """Minimal stdlib HTML parser to extract form actions and inputs from Keycloak/console HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._current = {
                "id": attr_map.get("id", ""),
                "action": html.unescape(attr_map.get("action", "")),
                "method": attr_map.get("method", "get").lower(),
                "inputs": {},
            }
            self.forms.append(self._current)
        elif tag == "input" and self._current is not None:
            name = attr_map.get("name", "")
            if name:
                self._current["inputs"][name] = html.unescape(attr_map.get("value", ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None


def parse_forms(document: str) -> list[dict[str, Any]]:
    parser = FormParser()
    parser.feed(document)
    return parser.forms


def read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"{path} is missing: run make bootstrap keycloak-users first")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _follow_redirects(
    client: httpx.Client, response: httpx.Response, *, max_hops: int = 8
) -> httpx.Response:
    for _ in range(max_hops):
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        location = response.headers.get("location")
        if not location:
            return response
        next_url = urljoin(str(response.url), location)
        response = client.get(next_url, follow_redirects=False)
    raise SystemExit("too many redirects during OIDC login")


def _allow_loopback_secure_cookies(client: httpx.Client) -> None:
    """Mirror W3C Secure Contexts (RFC 6265bis) in Python's CookieJar for loopback HTTP only.

    Browsers treat ``http://127.0.0.1`` and ``http://localhost`` as potentially trustworthy origins
    and return Keycloak 26's ``Secure; SameSite=None`` auth-session cookies over loopback HTTP.
    Python's stdlib ``http.cookiejar`` does not, so relax ``secure`` strictly for loopback hosts.
    """
    for cookie in client.cookies.jar:
        if cookie.secure and cookie.domain in {"127.0.0.1", "localhost"}:
            cookie.secure = False


def oidc_login(console_url: str, username: str, password: str) -> httpx.Client:
    """Authenticate a fresh httpx.Client through the real Keycloak HTML login form."""
    client = httpx.Client(timeout=30.0, follow_redirects=False)
    start = client.get(f"{console_url}/auth/login?next=/incidents")
    if start.status_code != 302:
        raise SystemExit(f"expected 302 from /auth/login, got {start.status_code}")
    login_page = _follow_redirects(client, start)
    if login_page.status_code != 200:
        raise SystemExit(f"Keycloak login page returned {login_page.status_code}")
    forms = parse_forms(login_page.text)
    kc_form = next((f for f in forms if f["id"] == "kc-form-login"), forms[0] if forms else None)
    if kc_form is None or not kc_form["action"]:
        raise SystemExit("could not locate Keycloak login form action")
    post_url = urljoin(str(login_page.url), kc_form["action"])
    parsed_post = urlparse(post_url)
    if parsed_post.scheme == "http" and parsed_post.hostname in {"127.0.0.1", "localhost"}:
        _allow_loopback_secure_cookies(client)
    submit = client.post(
        post_url,
        data={"username": username, "password": password, "credentialId": ""},
        follow_redirects=False,
    )
    if submit.status_code not in {302, 303}:
        raise SystemExit(f"Keycloak login POST failed for {username}: HTTP {submit.status_code}")
    landed = _follow_redirects(client, submit)
    if landed.status_code != 200 or not str(landed.url).startswith(f"{console_url}/incidents"):
        raise SystemExit(
            f"login for {username} landed unexpectedly on {landed.status_code} {landed.url}"
        )
    if "mesh_session" not in client.cookies:
        raise SystemExit(f"login for {username} did not set mesh_session cookie")
    return client


def _csrf_of(html_text: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    if match is None:
        raise SystemExit("csrf_token not found in console page")
    return match.group(1)


def _rpc(http: httpx.Client, method: str, params: dict[str, Any]) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
    return dict(http.post("/", json=body).raise_for_status().json())


def _wait_for_state(
    diag: httpx.Client, task_id: str, wanted: set[str], *, timeout: float = 120.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task: dict[str, Any] = _rpc(diag, "GetTask", {"id": task_id})["result"]
        if task["status"]["state"] in wanted:
            return task
        time.sleep(0.5)
    raise SystemExit(f"task {task_id} did not reach {wanted} within {timeout:.0f}s")


def _verify_console_jwks(console_url: str, key_path: Path) -> None:
    resp = httpx.get(f"{console_url}/.well-known/jwks.json", timeout=10.0).raise_for_status()
    doc = resp.json()
    if is_test_only(doc):
        raise SystemExit("console /.well-known/jwks.json must NOT carry mesh_test_only")
    pinned = public_jwk(load_private_key(key_path))["kid"]
    keys = parse_jwks(doc)
    if pinned not in keys:
        raise SystemExit(f"console JWKS does not hold local key {pinned}")
    print(f"console JWKS verified (kid {pinned}, production-safe)")


def _verify_audit_via_compose(incident_id: str, task_id: str) -> None:
    compose_raw = os.environ.get("MESH_COMPOSE")
    if not compose_raw:
        return
    cmd = [
        *shlex.split(compose_raw),
        "exec",
        "-T",
        "console",
        "mesh-audit-verify",
        "--json",
        "--include-events",
        "--min-events",
        "5",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise SystemExit(f"mesh-audit-verify failed: {proc.stderr or proc.stdout}")
    data = json.loads(proc.stdout)
    if not data.get("ok"):
        raise SystemExit(f"audit chain not ok: {data}")
    events = [e for e in data.get("events", []) if e.get("task_id") == task_id]
    kinds = {e["kind"] for e in events}
    if not {"incident_submitted", "review_shown", "decision_submitted"}.issubset(kinds):
        raise SystemExit(f"missing expected audit kinds for {incident_id}: got {kinds}")
    submitted = [e for e in events if e["kind"] == "decision_submitted"]
    if len(submitted) < 3:
        raise SystemExit(f"expected 3 decision_submitted events, got {len(submitted)}")
    print(
        f"audit chain verified: {data['count']} total events, head seq {data['head_seq']}, "
        f"{len(submitted)} decisions recorded for {incident_id}"
    )


def _service_token(env: dict[str, str], keycloak_url: str, scope: str) -> str:
    secret = (
        os.environ.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or env.get("KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET")
        or ""
    ).strip()
    if not secret:
        raise SystemExit(
            "KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET missing in .env.local: run make bootstrap"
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


def main(argv: list[str] | None = None) -> int:
    console_port = os.environ.get("MESH_CONSOLE_PORT", "18087")
    kc_port = os.environ.get("MESH_KEYCLOAK_PORT", "18089")
    parser = argparse.ArgumentParser(description="E2E verification of the HITL console + Keycloak")
    parser.add_argument("--console-url", default=f"http://127.0.0.1:{console_port}")
    parser.add_argument("--diagnosis-url", default="http://127.0.0.1:18092")
    parser.add_argument("--keycloak-url", default=f"http://127.0.0.1:{kc_port}")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.local")
    parser.add_argument("--key", type=Path, default=ROOT / ".local/keys/console-approver.pem")
    args = parser.parse_args(argv)

    console_url = args.console_url.rstrip("/")
    env = read_env_file(args.env_file)
    approver_pw = env.get("MESH_APPROVER_PASSWORD", "")
    viewer_pw = env.get("MESH_VIEWER_PASSWORD", "")
    if not approver_pw or not viewer_pw:
        raise SystemExit(
            "MESH_APPROVER_PASSWORD / MESH_VIEWER_PASSWORD missing: run make keycloak-users"
        )

    _verify_console_jwks(console_url, args.key)

    # 1. Public board before login
    public_before = httpx.get(f"{console_url}/avisos", timeout=10.0)
    if (
        public_before.status_code != 200
        or "frame-ancestors 'none'" not in public_before.headers.get("content-security-policy", "")
    ):
        raise SystemExit("public /avisos failed or missing strict CSP")

    # 2. Approver OIDC login through real Keycloak login form
    approver = oidc_login(console_url, "approver", approver_pw)
    viewer = oidc_login(console_url, "viewer", viewer_pw)
    diag_token = _service_token(env, args.keycloak_url, "a2a:review_incident")
    diag = httpx.Client(
        base_url=args.diagnosis_url.rstrip("/"),
        headers={**VERSION, "Authorization": f"Bearer {diag_token}"},
        timeout=60.0,
    )
    try:
        # 3. CSRF-less POST refused
        no_csrf = approver.post(
            f"{console_url}/incidents",
            data={"scenario_id": "renfe-r1-infrastructure", "fresh": "1"},
        )
        if no_csrf.status_code != 403:
            raise SystemExit(
                f"CSRF-less POST /incidents returned {no_csrf.status_code}, expected 403"
            )

        # 4. Create incident from recorded scenario
        list_page = approver.get(f"{console_url}/incidents")
        csrf = _csrf_of(list_page.text)
        create_resp = approver.post(
            f"{console_url}/incidents",
            data={"csrf_token": csrf, "scenario_id": "renfe-r1-infrastructure", "fresh": "1"},
        )
        if create_resp.status_code != 303:
            raise SystemExit(f"POST /incidents failed: HTTP {create_resp.status_code}")
        location = create_resp.headers["location"]
        task_id = location.rsplit("/", 1)[-1]

        # 5. Wait for input-required, load review page (logs review_shown)
        waiting = _wait_for_state(diag, task_id, {"TASK_STATE_INPUT_REQUIRED"})
        review_artifact = next(
            a for a in waiting["artifacts"] if a["metadata"]["mesh.contract"] == "review-request.v1"
        )
        review = review_artifact["parts"][0]["data"]
        incident_id = review["incident_id"]

        detail = approver.get(f"{console_url}/incidents/{task_id}")
        if detail.status_code != 200 or review["review_id"] not in detail.text:
            raise SystemExit("console detail page did not render pending review")
        csrf = _csrf_of(detail.text)

        # 6. CSRF-less review POST refused
        no_csrf_review = approver.post(
            f"{console_url}/incidents/{task_id}/review",
            data={"action_id": review["actions"][0]["action_id"], "decision": "reject"},
        )
        if no_csrf_review.status_code != 403:
            raise SystemExit(
                f"CSRF-less review POST returned {no_csrf_review.status_code}, expected 403"
            )

        # 7. Viewer can read detail (200) but gets 403 on decide (even with valid viewer CSRF)
        v_detail = viewer.get(f"{console_url}/incidents/{task_id}")
        if v_detail.status_code != 200:
            raise SystemExit(f"viewer read returned {v_detail.status_code}, expected 200")
        v_csrf = _csrf_of(v_detail.text)
        v_decide = viewer.post(
            f"{console_url}/incidents/{task_id}/review",
            data={
                "csrf_token": v_csrf,
                "action_id": review["actions"][0]["action_id"],
                "decision": "reject",
            },
        )
        if v_decide.status_code != 403:
            raise SystemExit(f"viewer decide returned {v_decide.status_code}, expected 403")

        # 8. Decide: approve one notice, edit one notice, reject the ticket proposal
        notices = [a for a in review["actions"] if a["skill"] == "publish_notice"]
        tickets = [a for a in review["actions"] if a["skill"] == "open_ticket"]
        if len(notices) < 2 or not tickets:
            raise SystemExit(
                f"unexpected actions in review: {[a['skill'] for a in review['actions']]}"
            )

        edited_action = notices[0]
        approved_action = notices[1]
        ticket_action = tickets[0]
        edited_title = f"{edited_action['payload']['title'][:95]} (revisat consola)"

        r_approve = approver.post(
            f"{console_url}/incidents/{task_id}/review",
            data={
                "csrf_token": csrf,
                "action_id": approved_action["action_id"],
                "decision": "approve",
            },
        )
        if r_approve.status_code != 303:
            raise SystemExit(f"approve failed: HTTP {r_approve.status_code}")

        r_edit = approver.post(
            f"{console_url}/incidents/{task_id}/review",
            data={
                "csrf_token": csrf,
                "action_id": edited_action["action_id"],
                "decision": "edit",
                "title": edited_title,
                "body": edited_action["payload"]["body"],
                "comment": "Editado desde check-console",
            },
        )
        if r_edit.status_code != 303:
            raise SystemExit(f"edit failed: HTTP {r_edit.status_code}")

        r_reject = approver.post(
            f"{console_url}/incidents/{task_id}/review",
            data={
                "csrf_token": csrf,
                "action_id": ticket_action["action_id"],
                "decision": "reject",
                "comment": "Ticket rechazado en check-console",
            },
        )
        if r_reject.status_code != 303:
            raise SystemExit(f"reject failed: HTTP {r_reject.status_code}")

        # 9. Wait for completion and verify side effects
        done = _wait_for_state(diag, task_id, {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED"})
        if done["status"]["state"] != "TASK_STATE_COMPLETED":
            raise SystemExit(f"task ended {done['status']['state']}")
        ticket_refs = [
            a for a in done["artifacts"] if a["metadata"]["mesh.contract"] == "ticket-ref.v1"
        ]
        if ticket_refs:
            raise SystemExit(f"a ticket was opened despite rejection: {ticket_refs}")

        # 10. Public /avisos (unauthenticated!) shows the edited title, AI disclosure, no links
        public_after = httpx.get(f"{console_url}/avisos", timeout=10.0)
        if public_after.status_code != 200 or html.escape(edited_title) not in public_after.text:
            raise SystemExit("edited notice did not appear on public /avisos")
        if "Art. 50" not in public_after.text:
            raise SystemExit("AI disclosure missing on public /avisos")
        for article in re.findall(r"<article.*?</article>", public_after.text, re.DOTALL):
            if "<a " in article:
                raise SystemExit("public notice article contains an unexpected hyperlink")

        # 11. Audit page & CLI chain verification
        audit_page = approver.get(f"{console_url}/audit")
        if audit_page.status_code != 200 or "Cadena válida" not in audit_page.text:
            raise SystemExit("console /audit page did not report valid chain")
        _verify_audit_via_compose(incident_id, task_id)

        # 12. Logout invalidates session
        logout = approver.post(f"{console_url}/auth/logout", data={"csrf_token": csrf})
        if logout.status_code != 303 or "/protocol/openid-connect/logout" not in logout.headers.get(
            "location", ""
        ):
            raise SystemExit(f"RP-initiated logout failed: {logout.status_code}")
        if approver.get(f"{console_url}/incidents").status_code != 302:
            raise SystemExit("session still accepted after logout")

        print(
            f"console E2E OK: {incident_id} ({task_id}) -> 1 approved, 1 edited (on /avisos), "
            "1 ticket rejected (0 opened), viewer 403, CSRF 403, logout OK"
        )
    finally:
        approver.close()
        viewer.close()
        diag.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
