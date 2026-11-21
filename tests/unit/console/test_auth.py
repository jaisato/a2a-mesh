"""OIDC Authorization Code + PKCE S256 authenticator: token checks, JWKS rotation, errors."""

import base64
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from a2a_mesh.console.auth import OidcAuthenticator, OidcError
from a2a_mesh.console.sessions import OidcFlow
from a2a_mesh.console.settings import ConsoleSettings


class FakeKeycloak:
    """In-memory RS256 OIDC provider for unit testing back-channel exchange and JWKS checks."""

    def __init__(self, issuer: str = "http://127.0.0.1:18089/realms/mesh") -> None:
        self.issuer = issuer
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "kc-key-1"
        self.jwks_hits = 0
        self.token_requests: list[dict[str, str]] = []
        self.next_token_response: dict[str, Any] | None = None
        self.fail_token = False
        self.fail_jwks = False

    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        jwk.update({"kid": self.kid, "alg": "RS256", "use": "sig"})
        return {"keys": [jwk]}

    def sign(
        self,
        claims: dict[str, Any],
        *,
        alg: str = "RS256",
        kid: str | None = None,
        secret: Any = None,
    ) -> str:
        headers: dict[str, Any] = {}
        if kid is not None:
            headers["kid"] = kid
        elif kid is None:
            headers["kid"] = self.kid
        signing_key = self.key if secret is None else secret
        return jwt.encode(claims, signing_key, algorithm=alg, headers=headers)

    def make_tokens(
        self,
        *,
        nonce: str,
        sub: str = "kc-sub-1",
        username: str = "approver",
        roles: list[str] | None = None,
        iss: str | None = None,
        id_aud: str = "console",
        access_azp: str = "console",
        access_sub: str | None = None,
        exp_offset: int = 300,
    ) -> dict[str, str]:
        now = int(time.time())
        issuer = iss or self.issuer
        id_token = self.sign(
            {
                "iss": issuer,
                "sub": sub,
                "aud": id_aud,
                "iat": now,
                "exp": now + exp_offset,
                "nonce": nonce,
                "preferred_username": username,
            }
        )
        access_token = self.sign(
            {
                "iss": issuer,
                "sub": access_sub or sub,
                "azp": access_azp,
                "aud": ["console", "account"],
                "iat": now,
                "exp": now + exp_offset,
                "preferred_username": username,
                "realm_access": {
                    "roles": ["incident-approver", "incident-viewer"] if roles is None else roles
                },
            }
        )
        return {"token_type": "Bearer", "id_token": id_token, "access_token": access_token}

    def transport(self) -> httpx2.MockTransport:
        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/certs"):
                self.jwks_hits += 1
                if self.fail_jwks:
                    return httpx2.Response(503)
                return httpx2.Response(200, json=self.jwks())
            if request.url.path.endswith("/token"):
                parsed = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
                self.token_requests.append(parsed)
                if self.fail_token:
                    return httpx2.Response(400, json={"error": "invalid_grant"})
                assert self.next_token_response is not None
                return httpx2.Response(200, json=self.next_token_response)
            return httpx2.Response(404)

        return httpx2.MockTransport(handler)


def _settings() -> ConsoleSettings:
    return ConsoleSettings.from_env(
        {
            "MESH_ENV": "test",
            "MESH_CONSOLE_PUBLIC_URL": "http://127.0.0.1:18087",
            "MESH_OIDC_ISSUER": "http://127.0.0.1:18089/realms/mesh",
            "MESH_OIDC_INTERNAL_URL": "http://keycloak:8080/realms/mesh",
            "MESH_OIDC_CLIENT_SECRET": "test-client-secret",
            "MESH_APPROVAL_SIGNING_KEY_PATH": "/run/secrets/console_approval_signing_key",
            "MESH_CONSOLE_DB_URL": "sqlite+aiosqlite:///:memory:",
        }
    )


def _flow() -> OidcFlow:
    return OidcFlow(
        state="state-abc",
        nonce="nonce-xyz",
        code_verifier="verifier-1234567890abcdef1234567890abcdef1234567890",
        next_path="/incidents",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )


def test_authorization_and_logout_urls_use_browser_issuer_and_pkce_s256() -> None:
    auth = OidcAuthenticator(_settings())
    flow = _flow()
    url = auth.authorization_url(flow)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(flow.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "http://127.0.0.1:18089/realms/mesh/protocol/openid-connect/auth"
    )
    assert qs["code_challenge"] == [expected_challenge]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [flow.state]
    assert qs["nonce"] == [flow.nonce]
    assert qs["redirect_uri"] == ["http://127.0.0.1:18087/auth/callback"]

    logout = auth.logout_url("id-hint")
    lqs = parse_qs(urlparse(logout).query)
    assert logout.startswith("http://127.0.0.1:18089/realms/mesh/protocol/openid-connect/logout?")
    assert lqs["id_token_hint"] == ["id-hint"]
    assert lqs["post_logout_redirect_uri"] == ["http://127.0.0.1:18087/avisos"]
    assert "id_token_hint" not in parse_qs(urlparse(auth.logout_url()).query)


@pytest.mark.anyio
async def test_exchange_code_verifies_tokens_over_backchannel_and_extracts_roles() -> None:
    kc = FakeKeycloak()
    flow = _flow()
    kc.next_token_response = kc.make_tokens(
        nonce=flow.nonce,
        roles=[
            "default-roles-mesh",
            "incident-approver",
            "incident-viewer",
            "offline_access",
            "uma_authorization",
        ],
    )
    auth = OidcAuthenticator(_settings(), transport=kc.transport())
    try:
        user = await auth.exchange_code("auth-code-1", flow)
        assert user.subject == "kc-sub-1"
        assert user.username == "approver"
        assert user.roles == ("incident-approver", "incident-viewer")
        assert kc.token_requests[0]["code"] == "auth-code-1"
        assert kc.token_requests[0]["code_verifier"] == flow.code_verifier
        assert kc.jwks_hits == 1

        # Second call reuses cached JWKS
        kc.next_token_response = kc.make_tokens(nonce=flow.nonce, roles=[])
        user2 = await auth.exchange_code("auth-code-2", flow)
        assert user2.roles == ()
        assert kc.jwks_hits == 1

        # Key rotation refreshes JWKS automatically
        kc.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        kc.kid = "kc-key-2"
        kc.next_token_response = kc.make_tokens(nonce=flow.nonce, roles=["incident-viewer"])
        user3 = await auth.exchange_code("auth-code-3", flow)
        assert user3.roles == ("incident-viewer",)
        assert kc.jwks_hits == 2
    finally:
        await auth.aclose()


@pytest.mark.anyio
async def test_exchange_code_rejects_bad_tokens_and_claims() -> None:
    kc = FakeKeycloak()
    flow = _flow()
    auth = OidcAuthenticator(_settings(), transport=kc.transport())
    try:
        with pytest.raises(OidcError, match="oidc_missing_code"):
            await auth.exchange_code("", flow)

        kc.fail_token = True
        with pytest.raises(OidcError, match="oidc_token_exchange_failed"):
            await auth.exchange_code("c", flow)
        kc.fail_token = False

        kc.next_token_response = {"access_token": "only-access"}
        with pytest.raises(OidcError, match="oidc_missing_tokens"):
            await auth.exchange_code("c", flow)

        # Wrong nonce
        kc.next_token_response = kc.make_tokens(nonce="wrong-nonce")
        with pytest.raises(OidcError, match="oidc_nonce_mismatch"):
            await auth.exchange_code("c", flow)

        # Wrong issuer (e.g. back-channel URL instead of browser-facing issuer)
        kc.next_token_response = kc.make_tokens(
            nonce=flow.nonce, iss="http://keycloak:8080/realms/mesh"
        )
        with pytest.raises(OidcError, match="oidc_invalid_issuer"):
            await auth.exchange_code("c", flow)

        # Wrong audience
        kc.next_token_response = kc.make_tokens(nonce=flow.nonce, id_aud="other-client")
        with pytest.raises(OidcError, match="oidc_invalid_audience"):
            await auth.exchange_code("c", flow)

        # Expired token
        kc.next_token_response = kc.make_tokens(nonce=flow.nonce, exp_offset=-120)
        with pytest.raises(OidcError, match="oidc_token_expired"):
            await auth.exchange_code("c", flow)

        # Subject mismatch between id_token and access_token
        kc.next_token_response = kc.make_tokens(nonce=flow.nonce, sub="u1", access_sub="u2")
        with pytest.raises(OidcError, match="oidc_subject_mismatch"):
            await auth.exchange_code("c", flow)

        # Access token for different client
        now = int(time.time())
        good_id = kc.make_tokens(nonce=flow.nonce)["id_token"]
        bad_access = kc.sign(
            {
                "iss": kc.issuer,
                "sub": "kc-sub-1",
                "azp": "other",
                "aud": "other",
                "iat": now,
                "exp": now + 60,
            }
        )
        kc.next_token_response = {"id_token": good_id, "access_token": bad_access}
        with pytest.raises(OidcError, match="oidc_access_token_client_mismatch"):
            await auth.exchange_code("c", flow)

        # Disallowed alg (HS256)
        hs_token = jwt.encode(
            {"sub": "x"},
            "secret-key-for-hs256-test-only-0123",
            algorithm="HS256",
            headers={"kid": kc.kid},
        )
        kc.next_token_response = {"id_token": hs_token, "access_token": hs_token}
        with pytest.raises(OidcError, match="oidc_disallowed_algorithm"):
            await auth.exchange_code("c", flow)

        # Malformed token
        kc.next_token_response = {"id_token": "not-a-jwt", "access_token": "not-a-jwt"}
        with pytest.raises(OidcError, match="oidc_token_malformed"):
            await auth.exchange_code("c", flow)

        # Missing kid
        no_kid = jwt.encode({"sub": "x"}, kc.key, algorithm="RS256")
        kc.next_token_response = {"id_token": no_kid, "access_token": no_kid}
        with pytest.raises(OidcError, match="oidc_missing_kid"):
            await auth.exchange_code("c", flow)

        # Unknown kid
        unknown_kid = jwt.encode(
            {"sub": "x"}, kc.key, algorithm="RS256", headers={"kid": "unknown"}
        )
        kc.next_token_response = {"id_token": unknown_kid, "access_token": unknown_kid}
        with pytest.raises(OidcError, match="oidc_unknown_kid"):
            await auth.exchange_code("c", flow)

        # JWKS unavailable
        kc.fail_jwks = True
        kc.next_token_response = {"id_token": unknown_kid, "access_token": unknown_kid}
        with pytest.raises(OidcError, match="oidc_jwks_unavailable"):
            await auth.exchange_code("c", flow)
        kc.fail_jwks = False

        # JWK with wrong use ("enc") or mismatched alg ("PS256") is refused
        bad_use_jwk = kc.jwks()["keys"][0]
        bad_use_jwk["use"] = "enc"
        bad_use_jwk["kid"] = "enc-kid"
        bad_alg_jwk = kc.jwks()["keys"][0]
        bad_alg_jwk["alg"] = "PS256"
        bad_alg_jwk["kid"] = "ps-kid"
        kc.jwks = lambda: {"keys": [bad_use_jwk, bad_alg_jwk]}  # type: ignore[method-assign]
        now = int(time.time())
        enc_tok = kc.sign(
            {
                "iss": kc.issuer,
                "sub": "u",
                "aud": "console",
                "iat": now,
                "exp": now + 60,
                "nonce": flow.nonce,
            },
            kid="enc-kid",
        )
        kc.next_token_response = {"id_token": enc_tok, "access_token": enc_tok}
        with pytest.raises(OidcError, match="oidc_invalid_jwk_use"):
            await auth.exchange_code("c", flow)
        ps_tok = kc.sign(
            {
                "iss": kc.issuer,
                "sub": "u",
                "aud": "console",
                "iat": now,
                "exp": now + 60,
                "nonce": flow.nonce,
            },
            kid="ps-kid",
        )
        kc.next_token_response = {"id_token": ps_tok, "access_token": ps_tok}
        with pytest.raises(OidcError, match="oidc_jwk_alg_mismatch"):
            await auth.exchange_code("c", flow)
    finally:
        await auth.aclose()
