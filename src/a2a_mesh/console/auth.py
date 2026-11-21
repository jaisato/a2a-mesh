"""OIDC Authorization Code + PKCE (S256) client for Keycloak.

Browser redirects (authorization and RP-initiated logout) target the browser-facing
``oidc_issuer`` URL (e.g. ``http://127.0.0.1:18089/realms/mesh`` locally), while back-channel
token exchanges and JWKS fetches use ``oidc_internal_url`` (e.g. ``http://keycloak:8080/realms/mesh``
over the Compose network). Both the ID token and access token are strictly verified against the
realm's JWKS with pinned signing algorithms (never ``none`` or ``HS*``), validating ``iss`` against
the browser-facing issuer, ``aud``, ``exp``, ``iat`` and ``nonce``. Roles are read from the verified
access token's ``realm_access.roles``.
"""

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx2
import jwt
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oauth2.client import OAuth2Client
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from jwt import PyJWK, PyJWKSet

from a2a_mesh.console.sessions import ROLE_APPROVER, ROLE_VIEWER, OidcFlow
from a2a_mesh.console.settings import ConsoleSettings

__all__ = [
    "KNOWN_MESH_ROLES",
    "AuthenticatedUser",
    "OidcAuthenticator",
    "OidcError",
]

KNOWN_MESH_ROLES: Final = frozenset({ROLE_VIEWER, ROLE_APPROVER})
_JWKS_TTL_SECONDS: Final = 300.0
_CLOCK_LEEWAY_SECONDS: Final = 30


class OidcError(ValueError):
    """OIDC login or token verification failed; ``code`` is fixed and never echoes tokens."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    subject: str
    username: str
    roles: tuple[str, ...]
    id_token: str


class OidcAuthenticator:
    """Authorization Code + PKCE S256 with authlib and strict PyJWT JWKS verification."""

    def __init__(
        self,
        settings: ConsoleSettings,
        *,
        http_client: httpx2.AsyncClient | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._http = http_client or httpx2.AsyncClient(
            transport=transport, timeout=15.0, follow_redirects=False
        )
        self._owns_http = http_client is None
        self._clock = clock
        self._jwks: dict[str, PyJWK] = {}
        self._jwks_expires = 0.0

    @property
    def redirect_uri(self) -> str:
        return f"{self._settings.public_url}/auth/callback"

    @property
    def authorize_endpoint(self) -> str:
        return f"{self._settings.oidc_issuer}/protocol/openid-connect/auth"

    @property
    def logout_endpoint(self) -> str:
        return f"{self._settings.oidc_issuer}/protocol/openid-connect/logout"

    @property
    def token_endpoint(self) -> str:
        return f"{self._settings.oidc_internal_url}/protocol/openid-connect/token"

    @property
    def jwks_endpoint(self) -> str:
        return f"{self._settings.oidc_internal_url}/protocol/openid-connect/certs"

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def authorization_url(self, flow: OidcFlow) -> str:
        """Build the Keycloak authorization URL with PKCE S256, state and nonce."""
        client = OAuth2Client(
            session=None,
            client_id=self._settings.oidc_client_id,
            redirect_uri=self.redirect_uri,
            scope="openid profile email",
            code_challenge_method="S256",
        )
        challenge = create_s256_code_challenge(flow.code_verifier)
        url, _ = client.create_authorization_url(
            self.authorize_endpoint,
            state=flow.state,
            nonce=flow.nonce,
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        return str(url)

    def logout_url(self, id_token_hint: str | None = None) -> str:
        """Build the RP-initiated logout redirect URL on Keycloak."""
        params: dict[str, str] = {
            "client_id": self._settings.oidc_client_id,
            "post_logout_redirect_uri": f"{self._settings.public_url}/avisos",
        }
        if id_token_hint:
            params["id_token_hint"] = id_token_hint
        return f"{self.logout_endpoint}?{urlencode(params)}"

    async def exchange_code(self, code: str, flow: OidcFlow) -> AuthenticatedUser:
        """Exchange the authorization code over the back-channel and verify ID + access tokens."""
        if not code:
            raise OidcError("oidc_missing_code")
        try:
            async with AsyncOAuth2Client(
                client_id=self._settings.oidc_client_id,
                client_secret=self._settings.oidc_client_secret,
                redirect_uri=self.redirect_uri,
                transport=self._transport,
                timeout=15.0,
            ) as oauth:
                token_response: dict[str, Any] = await oauth.fetch_token(
                    self.token_endpoint,
                    grant_type="authorization_code",
                    code=code,
                    code_verifier=flow.code_verifier,
                    redirect_uri=self.redirect_uri,
                )
        except Exception:  # noqa: BLE001 - map any OAuth/HTTP failure to a fixed error code
            raise OidcError("oidc_token_exchange_failed") from None
        id_token = token_response.get("id_token")
        access_token = token_response.get("access_token")
        if not isinstance(id_token, str) or not isinstance(access_token, str):
            raise OidcError("oidc_missing_tokens")
        id_claims = await self._verify_jwt(
            id_token,
            expected_audience=self._settings.oidc_client_id,
            required_claims=("exp", "iat", "iss", "sub", "aud", "nonce"),
        )
        if not secrets.compare_digest(str(id_claims.get("nonce", "")), flow.nonce):
            raise OidcError("oidc_nonce_mismatch")
        access_claims = await self._verify_jwt(
            access_token,
            expected_audience=None,
            required_claims=("exp", "iat", "iss", "sub"),
        )
        subject = str(id_claims["sub"])
        if str(access_claims["sub"]) != subject:
            raise OidcError("oidc_subject_mismatch")
        self._check_access_client(access_claims)
        roles = _extract_realm_roles(access_claims)
        username = (
            _nonempty_str(id_claims.get("preferred_username"))
            or _nonempty_str(access_claims.get("preferred_username"))
            or subject
        )
        return AuthenticatedUser(
            subject=subject,
            username=username,
            roles=roles,
            id_token=id_token,
        )

    def _check_access_client(self, claims: dict[str, Any]) -> None:
        client_id = self._settings.oidc_client_id
        azp = claims.get("azp")
        aud = claims.get("aud")
        aud_matches = (isinstance(aud, str) and aud == client_id) or (
            isinstance(aud, list) and client_id in aud
        )
        if azp != client_id and not aud_matches:
            raise OidcError("oidc_access_token_client_mismatch")

    async def _verify_jwt(
        self,
        token: str,
        *,
        expected_audience: str | None,
        required_claims: tuple[str, ...],
    ) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise OidcError("oidc_token_malformed") from None
        alg = header.get("alg")
        kid = header.get("kid")
        if not isinstance(alg, str) or alg not in self._settings.oidc_allowed_algs:
            raise OidcError("oidc_disallowed_algorithm")
        if not isinstance(kid, str) or not kid:
            raise OidcError("oidc_missing_kid")
        jwk = await self._get_jwk(kid)
        if jwk.public_key_use not in (None, "sig"):
            raise OidcError("oidc_invalid_jwk_use")
        if jwk.algorithm_name not in (None, alg):
            raise OidcError("oidc_jwk_alg_mismatch")
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                jwk.key,
                algorithms=[alg],
                audience=expected_audience,
                issuer=self._settings.oidc_issuer,
                leeway=_CLOCK_LEEWAY_SECONDS,
                options={
                    "require": list(required_claims),
                    "verify_aud": expected_audience is not None,
                },
            )
        except jwt.ExpiredSignatureError:
            raise OidcError("oidc_token_expired") from None
        except jwt.InvalidIssuerError:
            raise OidcError("oidc_invalid_issuer") from None
        except jwt.InvalidAudienceError:
            raise OidcError("oidc_invalid_audience") from None
        except jwt.InvalidTokenError:
            raise OidcError("oidc_invalid_token") from None
        return claims

    async def _get_jwk(self, kid: str) -> PyJWK:
        now = self._clock()
        if now >= self._jwks_expires or kid not in self._jwks:
            await self._refresh_jwks()
        jwk = self._jwks.get(kid)
        if jwk is None:
            raise OidcError("oidc_unknown_kid")
        return jwk

    async def _refresh_jwks(self) -> None:
        try:
            response = await self._http.get(self.jwks_endpoint)
            response.raise_for_status()
            document = response.json()
            key_set = PyJWKSet.from_dict(document)
        except Exception:  # noqa: BLE001 - map network/parse failure to fixed error code
            raise OidcError("oidc_jwks_unavailable") from None
        self._jwks = {key.key_id: key for key in key_set.keys if key.key_id}
        self._jwks_expires = self._clock() + _JWKS_TTL_SECONDS


def _extract_realm_roles(access_claims: dict[str, Any]) -> tuple[str, ...]:
    realm_access = access_claims.get("realm_access")
    if not isinstance(realm_access, dict):
        return ()
    raw_roles = realm_access.get("roles")
    if not isinstance(raw_roles, list):
        return ()
    return tuple(
        sorted({role for role in raw_roles if isinstance(role, str) and role in KNOWN_MESH_ROLES})
    )


def _nonempty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None
