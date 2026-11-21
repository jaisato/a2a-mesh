"""OAuth2 client-credentials token client and RS256 Bearer resource-server verifier.

Service-to-service A2A calls and P4 MCP calls authenticate with Keycloak ``client_credentials``
access tokens scoped to a single skill (or ``metrics:read``). Each resource server verifies the
incoming ``Authorization: Bearer <jwt>`` against the realm JWKS with pinned asymmetric algorithms
(never ``none`` or ``HS*``), validating ``iss``, ``aud``, ``exp``, ``iat``, ``nbf``, ``sub`` and
the required skill scope. Errors always carry a fixed machine code and never echo tokens or secrets.
"""

import asyncio
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlparse

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import PyJWK, PyJWKSet

__all__ = [
    "ALLOWED_ASYMMETRIC_ALGS",
    "AuthenticatedCaller",
    "BearerAuthError",
    "BearerTokenVerifier",
    "ClientCredentialsTokenSource",
    "OAuth2TokenError",
    "require_any_scope",
]

ALLOWED_ASYMMETRIC_ALGS: Final = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)
_DEFAULT_JWKS_TTL_SECONDS: Final = 300.0
_DEFAULT_UNKNOWN_KID_REFRESH_SECONDS: Final = 5.0
_DEFAULT_CLOCK_LEEWAY_SECONDS: Final = 30
_DEFAULT_REFRESH_MARGIN_SECONDS: Final = 30.0
_DEFAULT_TIMEOUT_SECONDS: Final = 10.0
_TOKEN_CHARSET: Final = re.compile(r"^[A-Za-z0-9._~+/=-]{1,16384}$")


def _validate_http_url(name: str, value: str) -> str:
    parsed = urlparse(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError(f"{name} must be an http(s) URL without query, fragment or credentials")
    return value


def _normalize_scope(scope: str | None) -> str:
    if not scope:
        return ""
    return " ".join(sorted({part for part in scope.split() if part}))


class OAuth2TokenError(RuntimeError):
    """Acquiring an OAuth2 access token failed; ``code`` is fixed and never echoes secrets."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class BearerAuthError(ValueError):
    """Incoming bearer authentication or authorization failed; ``code`` never echoes tokens."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True, slots=True)
class AuthenticatedCaller:
    """Verified OAuth2 service caller extracted from an access token."""

    subject: str
    client_id: str
    scopes: frozenset[str]


class ClientCredentialsTokenSource:
    """Async OAuth2 ``client_credentials`` client with per-scope caching and lock serialization.

    When constructed with ``default_scope="metrics:read"``, ``await source.token()`` also satisfies
    ``a2a_mesh.adapters.pregunta_dades.TokenSource``.
    """

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        default_scope: str | None = None,
        refresh_margin_seconds: float = _DEFAULT_REFRESH_MARGIN_SECONDS,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token_url = _validate_http_url("token_url", token_url)
        if not client_id.strip():
            raise ValueError("client_id must be non-empty")
        if not client_secret.strip():
            raise ValueError("client_secret must be non-empty")
        if refresh_margin_seconds < 0:
            raise ValueError("refresh_margin_seconds must be non-negative")
        self._client_id = client_id
        self._client_secret = client_secret
        self._default_scope = _normalize_scope(default_scope)
        self._refresh_margin = refresh_margin_seconds
        self._http = http_client or httpx.AsyncClient(
            transport=transport, timeout=timeout_seconds, follow_redirects=False
        )
        self._owns_http = http_client is None
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def token(self, scope: str | None = None) -> str:
        """Return a valid access token for ``scope`` (or ``default_scope``), refreshing near exp."""
        effective = self._default_scope if scope is None else _normalize_scope(scope)
        cached = self._cache.get(effective)
        if cached is not None and self._clock() < cached[1]:
            return cached[0]
        lock = self._locks.setdefault(effective, asyncio.Lock())
        async with lock:
            cached = self._cache.get(effective)
            if cached is not None and self._clock() < cached[1]:
                return cached[0]
            access_token, expires_in = await self._fetch_token(effective)
            ttl = max(0.0, expires_in - self._refresh_margin)
            self._cache[effective] = (access_token, self._clock() + ttl)
            return access_token

    async def _fetch_token(self, scope: str) -> tuple[str, float]:
        form: dict[str, str] = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        if scope:
            form["scope"] = scope
        try:
            response = await self._http.post(
                self._token_url,
                data=form,
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            document: Any = response.json()
        except Exception:  # noqa: BLE001 - map any HTTP/JSON error to a fixed code without secrets
            raise OAuth2TokenError("token_request_failed") from None
        if not isinstance(document, dict):
            raise OAuth2TokenError("token_response_invalid")
        raw_token = document.get("access_token")
        if not isinstance(raw_token, str) or not _TOKEN_CHARSET.fullmatch(raw_token):
            raise OAuth2TokenError("missing_access_token")
        raw_exp = document.get("expires_in", 300)
        if isinstance(raw_exp, bool) or not isinstance(raw_exp, int | float) or raw_exp <= 0:
            raise OAuth2TokenError("token_response_invalid")
        return raw_token, float(raw_exp)


class BearerTokenVerifier:
    """Verifies incoming OAuth2 Bearer JWTs against the realm JWKS with pinned algorithms."""

    def __init__(
        self,
        jwks_url: str,
        issuer: str,
        audience: str,
        *,
        allowed_algs: tuple[str, ...] = ("RS256",),
        jwks_ttl_seconds: float = _DEFAULT_JWKS_TTL_SECONDS,
        unknown_kid_refresh_interval_seconds: float = _DEFAULT_UNKNOWN_KID_REFRESH_SECONDS,
        clock_leeway_seconds: int = _DEFAULT_CLOCK_LEEWAY_SECONDS,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._jwks_url = _validate_http_url("jwks_url", jwks_url)
        if not issuer.strip():
            raise ValueError("issuer must be non-empty")
        if not audience.strip():
            raise ValueError("audience must be non-empty")
        if not allowed_algs or any(alg not in ALLOWED_ASYMMETRIC_ALGS for alg in allowed_algs):
            raise ValueError("allowed_algs must list one or more asymmetric JWS algorithms")
        self._issuer = issuer.rstrip("/")
        self._audience = audience
        self._allowed_algs = frozenset(allowed_algs)
        self._jwks_ttl = jwks_ttl_seconds
        self._unknown_kid_interval = unknown_kid_refresh_interval_seconds
        self._leeway = clock_leeway_seconds
        self._http = http_client or httpx.AsyncClient(
            transport=transport, timeout=timeout_seconds, follow_redirects=False
        )
        self._owns_http = http_client is None
        self._clock = clock
        self._jwks: dict[str, PyJWK] = {}
        self._jwks_expires = 0.0
        self._last_refresh = float("-inf")
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def verify_header(self, authorization: str | None) -> AuthenticatedCaller:
        """Verify an HTTP ``Authorization`` header value and return the authenticated caller."""
        if not authorization or not authorization.strip():
            raise BearerAuthError(401, "missing_bearer")
        parts = authorization.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise BearerAuthError(401, "invalid_scheme")
        token = parts[1].strip()
        if not token or any(ch.isspace() for ch in token):
            raise BearerAuthError(401, "token_malformed")
        return await self.verify_token(token)

    async def verify_token(self, token: str) -> AuthenticatedCaller:
        """Verify a raw compact JWT string against cached realm JWKS."""
        if not _TOKEN_CHARSET.fullmatch(token) or token.count(".") != 2:
            raise BearerAuthError(401, "token_malformed")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise BearerAuthError(401, "token_malformed") from None
        alg = header.get("alg")
        kid = header.get("kid")
        if not isinstance(alg, str) or alg not in self._allowed_algs:
            raise BearerAuthError(401, "disallowed_algorithm")
        if not isinstance(kid, str) or not kid.strip():
            raise BearerAuthError(401, "missing_kid")
        jwk = await self._get_jwk(kid)
        if jwk.public_key_use not in (None, "sig"):
            raise BearerAuthError(401, "invalid_jwk_use")
        if jwk.algorithm_name not in (None, alg):
            raise BearerAuthError(401, "jwk_alg_mismatch")
        if isinstance(jwk.key, RSAPublicKey) and jwk.key.key_size < 2048:
            raise BearerAuthError(401, "invalid_token")
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                jwk.key,
                algorithms=[alg],
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={
                    "require": ["exp", "iat", "iss", "aud", "sub"],
                    "verify_aud": True,
                    "verify_iss": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                },
            )
        except jwt.ExpiredSignatureError:
            raise BearerAuthError(401, "token_expired") from None
        except jwt.ImmatureSignatureError:
            raise BearerAuthError(401, "token_not_yet_valid") from None
        except jwt.InvalidIssuerError:
            raise BearerAuthError(401, "invalid_issuer") from None
        except jwt.InvalidAudienceError:
            raise BearerAuthError(401, "invalid_audience") from None
        except jwt.MissingRequiredClaimError as error:
            if error.claim == "sub":
                raise BearerAuthError(401, "missing_subject") from None
            if error.claim == "aud":
                raise BearerAuthError(401, "invalid_audience") from None
            if error.claim == "iss":
                raise BearerAuthError(401, "invalid_issuer") from None
            raise BearerAuthError(401, "invalid_token") from None
        except jwt.InvalidTokenError:
            raise BearerAuthError(401, "invalid_token") from None

        raw_sub = claims.get("sub")
        if not isinstance(raw_sub, str) or not raw_sub.strip():
            raise BearerAuthError(401, "missing_subject")
        subject = raw_sub.strip()
        raw_azp = claims.get("azp")
        raw_cid = claims.get("client_id")
        if isinstance(raw_azp, str) and raw_azp.strip():
            client_id = raw_azp.strip()
        elif isinstance(raw_cid, str) and raw_cid.strip():
            client_id = raw_cid.strip()
        else:
            client_id = subject
        raw_scope = claims.get("scope")
        scopes = (
            frozenset(part for part in raw_scope.split() if part)
            if isinstance(raw_scope, str)
            else frozenset()
        )
        return AuthenticatedCaller(subject=subject, client_id=client_id, scopes=scopes)

    async def _get_jwk(self, kid: str) -> PyJWK:
        now = self._clock()
        if now < self._jwks_expires and kid in self._jwks:
            return self._jwks[kid]
        async with self._lock:
            now = self._clock()
            expired = now >= self._jwks_expires
            missing = kid not in self._jwks
            if expired or (missing and (now - self._last_refresh) >= self._unknown_kid_interval):
                await self._refresh_jwks()
            jwk = self._jwks.get(kid)
        if jwk is None:
            raise BearerAuthError(401, "unknown_kid")
        return jwk

    async def _refresh_jwks(self) -> None:
        try:
            response = await self._http.get(self._jwks_url, headers={"Accept": "application/json"})
            response.raise_for_status()
            document = response.json()
            key_set = PyJWKSet.from_dict(document)
        except Exception:  # noqa: BLE001 - map any HTTP/JSON/JWK failure to a fixed code
            raise BearerAuthError(401, "jwks_unavailable") from None
        else:
            now = self._clock()
            self._jwks = {key.key_id: key for key in key_set.keys if key.key_id}
            self._jwks_expires = now + self._jwks_ttl
        finally:
            # Rate-limit unknown-kid refreshes even while the IdP JWKS endpoint is down.
            self._last_refresh = self._clock()


def require_any_scope(caller: AuthenticatedCaller, required_scopes: Collection[str]) -> None:
    """Require that ``caller`` holds at least one scope in ``required_scopes`` (else 403)."""
    if not any(scope in caller.scopes for scope in required_scopes):
        raise BearerAuthError(403, "insufficient_scope")
