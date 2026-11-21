"""Unit tests for OAuth2 client-credentials token client and RS256 bearer verifier."""

import asyncio
import json
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from a2a_mesh.adapters.pregunta_dades import TokenSource
from a2a_mesh.security import (
    AuthenticatedCaller,
    BearerAuthError,
    BearerTokenVerifier,
    ClientCredentialsTokenSource,
    OAuth2TokenError,
    require_any_scope,
)

ISSUER = "https://auth.mesh.jasato.com/realms/mesh"
TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"


class _RsaIdp:
    """In-memory RS256 issuer + JWKS server for deterministic bearer tests."""

    def __init__(self, kid: str = "rsa-k1") -> None:
        self.keys: dict[str, tuple[rsa.RSAPrivateKey, dict[str, Any]]] = {}
        self.primary_kid = kid
        self.add_key(kid)
        self.jwks_requests = 0
        self.jwks_status = 200

    def add_key(
        self,
        kid: str,
        *,
        use: str | None = "sig",
        alg: str | None = "RS256",
        key_size: int = 2048,
    ) -> rsa.RSAPrivateKey:
        private = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        jwk["kid"] = kid
        if use is not None:
            jwk["use"] = use
        if alg is not None:
            jwk["alg"] = alg
        self.keys[kid] = (private, jwk)
        return private

    def sign(
        self,
        claims: dict[str, Any],
        *,
        kid: str | None = None,
        headers: dict[str, Any] | None = None,
        alg: str = "RS256",
        key_override: Any = None,
    ) -> str:
        chosen_kid = self.primary_kid if kid is None else kid
        key = key_override if key_override is not None else self.keys[chosen_kid][0]
        hdr: dict[str, Any] = {}
        if chosen_kid:
            hdr["kid"] = chosen_kid
        if headers:
            hdr.update(headers)
        return str(jwt.encode(claims, key, algorithm=alg, headers=hdr))

    def valid_claims(self, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        base: dict[str, Any] = {
            "iss": ISSUER,
            "sub": "svc-account-uuid-1",
            "azp": "diagnosis-worker",
            "aud": "comms-agent",
            "scope": "a2a:draft_notice",
            "iat": now - 5,
            "exp": now + 300,
        }
        base.update(overrides)
        return base

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == JWKS_URL
            self.jwks_requests += 1
            if self.jwks_status != 200:
                return httpx.Response(self.jwks_status, text="down")
            return httpx.Response(200, json={"keys": [jwk for _, jwk in self.keys.values()]})

        return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_client_credentials_caches_per_scope_serializes_and_refreshes() -> None:
    calls: list[dict[str, str]] = []
    now = [100.0]

    def handler(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        calls.append(form)
        scope = form.get("scope", "")
        slug = scope.replace(":", "_").replace(" ", "_")
        return httpx.Response(
            200,
            json={"access_token": f"tok-{len(calls)}-{slug}", "expires_in": 120},
        )

    source = ClientCredentialsTokenSource(
        TOKEN_URL,
        "diagnosis-worker",
        "super-secret-value",
        default_scope="metrics:read",
        refresh_margin_seconds=30.0,
        transport=httpx.MockTransport(handler),
        clock=lambda: now[0],
    )
    try:
        # Satisfies pregunta_dades.TokenSource protocol when default_scope is set.
        as_protocol: TokenSource = source
        default_tok = await as_protocol.token()
        assert default_tok.startswith("tok-1-")
        assert calls[-1]["scope"] == "metrics:read"
        assert calls[-1]["grant_type"] == "client_credentials"
        assert calls[-1]["client_id"] == "diagnosis-worker"
        assert calls[-1]["client_secret"] == "super-secret-value"

        # Normalized scope order hits the same cache entry and coalesces concurrent callers.
        t1, t2 = await asyncio.gather(
            source.token("a2a:publish_notice a2a:draft_notice"),
            source.token("a2a:draft_notice a2a:publish_notice"),
        )
        assert t1 == t2
        assert len(calls) == 2

        # Distinct scope gets its own cached token without affecting the first.
        t3 = await source.token("a2a:open_ticket")
        assert t3 != t1
        assert len(calls) == 3

        # Inside TTL: cached.
        now[0] = 180.0
        assert await source.token("a2a:open_ticket") == t3
        assert len(calls) == 3

        # Past refresh margin (100 + 120 - 30 = 190): refreshes.
        now[0] = 190.0
        t4 = await source.token("a2a:open_ticket")
        assert t4 != t3
        assert len(calls) == 4
    finally:
        await source.aclose()


@pytest.mark.anyio
async def test_client_credentials_maps_errors_without_leaking_secret() -> None:
    secret = "never-leak-this-secret-999"
    responses: list[httpx.Response] = [
        httpx.Response(401, json={"error": "invalid_client", "detail": secret}),
        httpx.Response(200, json=["not-a-dict"]),
        httpx.Response(200, json={"access_token": "has space", "expires_in": 60}),
        httpx.Response(200, json={"access_token": "valid.jwt.tok", "expires_in": 0}),
        httpx.Response(200, json={"access_token": "valid.jwt.tok", "expires_in": True}),
    ]
    expected_codes = [
        "token_request_failed",
        "token_response_invalid",
        "missing_access_token",
        "token_response_invalid",
        "token_response_invalid",
    ]
    source = ClientCredentialsTokenSource(
        TOKEN_URL,
        "mesh-intake",
        secret,
        transport=httpx.MockTransport(lambda _: responses.pop(0)),
    )
    try:
        for expected in expected_codes:
            with pytest.raises(OAuth2TokenError) as exc:
                await source.token("a2a:diagnose_incident")
            assert exc.value.code == expected
            assert secret not in str(exc.value)
    finally:
        await source.aclose()


def test_client_credentials_and_verifier_validate_constructor_arguments() -> None:
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        ClientCredentialsTokenSource("ftp://auth/token", "c", "s")
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        ClientCredentialsTokenSource(f"{TOKEN_URL}?x=1", "c", "s")
    with pytest.raises(ValueError, match="client_id"):
        ClientCredentialsTokenSource(TOKEN_URL, "  ", "s")
    with pytest.raises(ValueError, match="client_secret"):
        ClientCredentialsTokenSource(TOKEN_URL, "c", "")
    with pytest.raises(ValueError, match="refresh_margin"):
        ClientCredentialsTokenSource(TOKEN_URL, "c", "s", refresh_margin_seconds=-1.0)

    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        BearerTokenVerifier("file:///jwks.json", ISSUER, "comms-agent")
    with pytest.raises(ValueError, match="issuer"):
        BearerTokenVerifier(JWKS_URL, "", "comms-agent")
    with pytest.raises(ValueError, match="audience"):
        BearerTokenVerifier(JWKS_URL, ISSUER, " ")
    for bad_algs in ((), ("none",), ("HS256",), ("RS256", "HS256")):
        with pytest.raises(ValueError, match="allowed_algs"):
            BearerTokenVerifier(JWKS_URL, ISSUER, "comms-agent", allowed_algs=bad_algs)


@pytest.mark.anyio
async def test_bearer_verifier_accepts_valid_token_and_extracts_caller() -> None:
    idp = _RsaIdp()
    verifier = BearerTokenVerifier(JWKS_URL, ISSUER, "comms-agent", transport=idp.transport())
    try:
        tok = idp.sign(idp.valid_claims(aud=["comms-agent", "other"], scope="a2a:draft_notice x"))
        caller = await verifier.verify_header(f"Bearer {tok}")
        assert caller == AuthenticatedCaller(
            subject="svc-account-uuid-1",
            client_id="diagnosis-worker",
            scopes=frozenset({"a2a:draft_notice", "x"}),
        )
        require_any_scope(caller, ("a2a:draft_notice",))
        with pytest.raises(BearerAuthError) as exc:
            require_any_scope(caller, ("a2a:publish_notice",))
        assert (exc.value.status_code, exc.value.code) == (403, "insufficient_scope")

        # Fallback client_id resolution: client_id claim, then subject.
        cid_tok = idp.sign(
            {k: v for k, v in idp.valid_claims(client_id="c-alt").items() if k != "azp"}
        )
        assert (await verifier.verify_token(cid_tok)).client_id == "c-alt"
        sub_only = idp.sign({k: v for k, v in idp.valid_claims().items() if k != "azp"})
        assert (await verifier.verify_token(sub_only)).client_id == "svc-account-uuid-1"
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_bearer_verifier_attack_matrix() -> None:
    idp = _RsaIdp()
    other_idp = _RsaIdp("rsa-k1")
    ec_priv = ec.generate_private_key(ec.SECP256R1())
    now = int(time.time())
    verifier = BearerTokenVerifier(JWKS_URL, ISSUER, "comms-agent", transport=idp.transport())
    try:
        # Header parsing errors.
        for header, expected in [
            (None, "missing_bearer"),
            ("   ", "missing_bearer"),
            ("Basic abc123", "invalid_scheme"),
            ("Bearer", "invalid_scheme"),
            ("Bearer a b", "token_malformed"),
            ("Bearer not-a-jwt", "token_malformed"),
            ("Bearer a.b.c", "token_malformed"),
        ]:
            with pytest.raises(BearerAuthError) as exc:
                await verifier.verify_header(header)
            assert (exc.value.status_code, exc.value.code) == (401, expected), header

        # Algorithm confusion attacks: none, HS256, ES256.
        alg_none = jwt.encode(idp.valid_claims(), "", algorithm="none", headers={"kid": "rsa-k1"})
        alg_hs = jwt.encode(
            idp.valid_claims(),
            "shared-secret-key-at-least-32-bytes!",
            algorithm="HS256",
            headers={"kid": "rsa-k1"},
        )
        alg_es = jwt.encode(
            idp.valid_claims(), ec_priv, algorithm="ES256", headers={"kid": "rsa-k1"}
        )
        for bad_tok in (alg_none, alg_hs, alg_es):
            with pytest.raises(BearerAuthError) as exc:
                await verifier.verify_token(bad_tok)
            assert (exc.value.status_code, exc.value.code) == (401, "disallowed_algorithm")

        # Missing kid, unknown kid, forged signature, wrong issuer, wrong audience, expired, nbf,
        # missing sub/iat/exp/aud/iss.
        cases: list[tuple[str, str]] = [
            (
                idp.sign(idp.valid_claims(), kid="", key_override=idp.keys["rsa-k1"][0]),
                "missing_kid",
            ),
            (
                idp.sign(idp.valid_claims(), kid="nope", key_override=idp.keys["rsa-k1"][0]),
                "unknown_kid",
            ),
            (other_idp.sign(idp.valid_claims()), "invalid_token"),
            (idp.sign(idp.valid_claims(iss="https://evil.example/realms/mesh")), "invalid_issuer"),
            (idp.sign(idp.valid_claims(aud="ops-agent")), "invalid_audience"),
            (idp.sign(idp.valid_claims(exp=now - 120)), "token_expired"),
            (idp.sign(idp.valid_claims(nbf=now + 120)), "token_not_yet_valid"),
            (idp.sign(idp.valid_claims(sub="   ")), "missing_subject"),
            (
                idp.sign({k: v for k, v in idp.valid_claims().items() if k != "sub"}),
                "missing_subject",
            ),
            (
                idp.sign({k: v for k, v in idp.valid_claims().items() if k != "aud"}),
                "invalid_audience",
            ),
            (
                idp.sign({k: v for k, v in idp.valid_claims().items() if k != "iss"}),
                "invalid_issuer",
            ),
            (
                idp.sign({k: v for k, v in idp.valid_claims().items() if k != "iat"}),
                "invalid_token",
            ),
        ]
        for token, expected in cases:
            with pytest.raises(BearerAuthError) as exc:
                await verifier.verify_token(token)
            assert (exc.value.status_code, exc.value.code) == (401, expected), expected
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_bearer_verifier_jwk_use_alg_rate_limit_rotation_and_unavailable() -> None:
    idp = _RsaIdp("k1")
    idp.add_key("enc-key", use="enc", alg="RS256")
    idp.add_key("wrong-alg-key", use="sig", alg="RS384")
    clock = [1000.0]
    verifier = BearerTokenVerifier(
        JWKS_URL,
        ISSUER,
        "comms-agent",
        jwks_ttl_seconds=300.0,
        unknown_kid_refresh_interval_seconds=5.0,
        transport=idp.transport(),
        clock=lambda: clock[0],
    )
    try:
        # Initial fetch caches k1.
        await verifier.verify_token(idp.sign(idp.valid_claims(), kid="k1"))
        assert idp.jwks_requests == 1

        # Reject JWK use != sig and alg != RS256.
        with pytest.raises(BearerAuthError) as enc_exc:
            await verifier.verify_token(idp.sign(idp.valid_claims(), kid="enc-key"))
        assert enc_exc.value.code == "invalid_jwk_use"

        with pytest.raises(BearerAuthError) as alg_exc:
            await verifier.verify_token(idp.sign(idp.valid_claims(), kid="wrong-alg-key"))
        assert alg_exc.value.code == "jwk_alg_mismatch"

        # Reject weak RSA keys (< 2048 bits) even if present in JWKS.
        idp.add_key("weak-1024", key_size=1024)
        # Force refresh via TTL expiry to load weak-1024 alongside k1.
        clock[0] = 1350.0
        with pytest.warns(jwt.InsecureKeyLengthWarning):
            weak_tok = idp.sign(idp.valid_claims(), kid="weak-1024")
        with pytest.raises(BearerAuthError) as weak_exc:
            await verifier.verify_token(weak_tok)
        assert (weak_exc.value.status_code, weak_exc.value.code) == (401, "invalid_token")
        assert idp.jwks_requests == 2

        # Unknown kid within 5s rate-limit window must NOT hammer JWKS.
        clock[0] = 1352.0
        with pytest.raises(BearerAuthError) as unk1:
            await verifier.verify_token(
                idp.sign(idp.valid_claims(), kid="k2", key_override=idp.keys["k1"][0])
            )
        assert unk1.value.code == "unknown_kid"
        assert idp.jwks_requests == 2

        # Failed unknown-kid refresh during IdP outage still enforces the 5s cooldown.
        idp.jwks_status = 503
        clock[0] = 1356.0
        with pytest.raises(BearerAuthError) as outage_exc:
            await verifier.verify_token(
                idp.sign(idp.valid_claims(), kid="k2", key_override=idp.keys["k1"][0])
            )
        assert outage_exc.value.code == "jwks_unavailable"
        assert idp.jwks_requests == 3
        clock[0] = 1358.0
        with pytest.raises(BearerAuthError) as cooled_exc:
            await verifier.verify_token(
                idp.sign(idp.valid_claims(), kid="k2", key_override=idp.keys["k1"][0])
            )
        assert cooled_exc.value.code == "unknown_kid"
        assert idp.jwks_requests == 3
        idp.jwks_status = 200

        # Key rotation: after 5s, unknown kid triggers a single refresh and succeeds with new k2.
        idp.add_key("k2")
        clock[0] = 1362.0
        caller = await verifier.verify_token(idp.sign(idp.valid_claims(), kid="k2"))
        assert caller.subject == "svc-account-uuid-1"
        assert idp.jwks_requests == 4

        # After TTL expires, JWKS unavailable fails closed with jwks_unavailable.
        idp.jwks_status = 503
        clock[0] = 1700.0
        with pytest.raises(BearerAuthError) as unavail:
            await verifier.verify_token(idp.sign(idp.valid_claims(), kid="k2"))
        assert (unavail.value.status_code, unavail.value.code) == (401, "jwks_unavailable")
    finally:
        await verifier.aclose()
