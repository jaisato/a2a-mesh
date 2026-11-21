"""Configuration for the operator console: fails closed on missing secrets or insecure URLs."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

from a2a_mesh.security import TEST_ENVIRONMENTS, mesh_env, require_test_env

__all__ = ["DEFAULT_SCENARIOS_DIR", "ConsoleSettings"]

DEFAULT_SCENARIOS_DIR: Final = Path(__file__).resolve().parents[3] / "evals" / "scenarios"
_ALLOWED_ASYMMETRIC_ALGS: Final = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)
_MIN_APPROVAL_TTL: Final = 180
_MAX_APPROVAL_TTL: Final = 600


def _clean_url(
    name: str, value: str, *, require_https_in_prod: bool, env: Mapping[str, str]
) -> str:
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
    if require_https_in_prod and parsed.scheme != "https":
        require_test_env(f"{name} over plain HTTP", env)
    return value.rstrip("/")


def _parse_algs(raw: str) -> tuple[str, ...]:
    algs = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not algs or any(alg not in _ALLOWED_ASYMMETRIC_ALGS for alg in algs):
        raise ValueError(
            "MESH_OIDC_ALLOWED_ALGS must list one or more asymmetric JWS algorithms (e.g. RS256)"
        )
    return algs


def _parse_int(name: str, raw: str, *, low: int, high: int) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


@dataclass(frozen=True, slots=True)
class ConsoleSettings:
    environment: str
    port: int
    public_url: str
    oidc_issuer: str
    oidc_internal_url: str
    oidc_client_id: str
    oidc_client_secret: str
    oidc_allowed_algs: tuple[str, ...]
    approval_signing_key_path: Path
    approval_issuer: str
    approval_ttl_seconds: int
    db_url: str
    db_password: str
    diagnosis_url: str
    comms_url: str
    scenarios_dir: Path
    session_idle_seconds: int
    session_absolute_seconds: int
    service_client_id: str = "console-service"
    service_client_secret: str | None = None
    service_token_url: str | None = None

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ConsoleSettings":
        values = os.environ if env is None else env
        current_env = mesh_env(values)
        public_raw = values.get("MESH_CONSOLE_PUBLIC_URL")
        if not public_raw:
            raise ValueError("MESH_CONSOLE_PUBLIC_URL is required")
        public_url = _clean_url(
            "MESH_CONSOLE_PUBLIC_URL", public_raw, require_https_in_prod=True, env=values
        )
        issuer_raw = values.get("MESH_OIDC_ISSUER")
        if not issuer_raw:
            raise ValueError("MESH_OIDC_ISSUER is required")
        oidc_issuer = _clean_url(
            "MESH_OIDC_ISSUER", issuer_raw, require_https_in_prod=True, env=values
        )
        internal_raw = values.get("MESH_OIDC_INTERNAL_URL") or oidc_issuer
        oidc_internal_url = _clean_url(
            "MESH_OIDC_INTERNAL_URL", internal_raw, require_https_in_prod=False, env=values
        )
        client_secret = values.get("MESH_OIDC_CLIENT_SECRET") or ""
        if not client_secret:
            raise ValueError("MESH_OIDC_CLIENT_SECRET is required")
        service_client_id = (
            values.get("MESH_CONSOLE_SERVICE_CLIENT_ID") or "console-service"
        ).strip()
        service_client_secret = (
            values.get("MESH_CONSOLE_SERVICE_CLIENT_SECRET") or ""
        ).strip() or None
        if service_client_secret is None and current_env not in TEST_ENVIRONMENTS:
            raise ValueError("MESH_CONSOLE_SERVICE_CLIENT_SECRET is required")
        token_raw = (
            values.get("MESH_OIDC_TOKEN_URL")
            or f"{oidc_internal_url}/protocol/openid-connect/token"
        )
        service_token_url = _clean_url(
            "MESH_OIDC_TOKEN_URL", token_raw, require_https_in_prod=False, env=values
        )
        key_raw = values.get("MESH_APPROVAL_SIGNING_KEY_PATH") or ""
        if not key_raw:
            raise ValueError("MESH_APPROVAL_SIGNING_KEY_PATH is required")
        db_url = values.get(
            "MESH_CONSOLE_DB_URL",
            "postgresql+asyncpg://mesh_console@postgres:5432/mesh_console",
        )
        db_password = values.get("MESH_CONSOLE_DB_PASSWORD") or ""
        if not db_url.startswith("sqlite") and not db_password:
            raise ValueError("MESH_CONSOLE_DB_PASSWORD is required for the console database")
        diagnosis_url = _clean_url(
            "MESH_DIAGNOSIS_URL",
            values.get("MESH_DIAGNOSIS_URL", "http://diagnosis-agent:8080"),
            require_https_in_prod=False,
            env=values,
        )
        comms_url = _clean_url(
            "MESH_COMMS_URL",
            values.get("MESH_COMMS_URL", "http://comms-agent:8080"),
            require_https_in_prod=False,
            env=values,
        )
        idle = _parse_int(
            "MESH_SESSION_IDLE_SECONDS",
            values.get("MESH_SESSION_IDLE_SECONDS", "1800"),
            low=60,
            high=86400,
        )
        absolute = _parse_int(
            "MESH_SESSION_ABSOLUTE_SECONDS",
            values.get("MESH_SESSION_ABSOLUTE_SECONDS", "28800"),
            low=idle,
            high=86400,
        )
        approval_ttl = _parse_int(
            "MESH_APPROVAL_TTL_SECONDS",
            values.get("MESH_APPROVAL_TTL_SECONDS", "600"),
            low=_MIN_APPROVAL_TTL,
            high=_MAX_APPROVAL_TTL,
        )
        scenarios_raw = values.get("MESH_SCENARIOS_DIR")
        scenarios_dir = Path(scenarios_raw) if scenarios_raw else DEFAULT_SCENARIOS_DIR
        return cls(
            environment=current_env,
            port=_parse_int("PORT", values.get("PORT", "8080"), low=1, high=65535),
            public_url=public_url,
            oidc_issuer=oidc_issuer,
            oidc_internal_url=oidc_internal_url,
            oidc_client_id=values.get("MESH_OIDC_CLIENT_ID", "console"),
            oidc_client_secret=client_secret,
            oidc_allowed_algs=_parse_algs(values.get("MESH_OIDC_ALLOWED_ALGS", "RS256")),
            approval_signing_key_path=Path(key_raw),
            approval_issuer=values.get("MESH_APPROVAL_ISSUER", "mesh-console"),
            approval_ttl_seconds=approval_ttl,
            db_url=db_url,
            db_password=db_password,
            diagnosis_url=diagnosis_url,
            comms_url=comms_url,
            scenarios_dir=scenarios_dir,
            session_idle_seconds=idle,
            session_absolute_seconds=absolute,
            service_client_id=service_client_id,
            service_client_secret=service_client_secret,
            service_token_url=service_token_url,
        )
