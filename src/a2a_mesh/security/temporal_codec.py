"""AES-256-GCM Temporal ``PayloadCodec`` with key rotation and fail-closed decryption.

Temporal Server stores workflow histories (incidents, diagnoses, review decisions, approval tokens)
in Postgres. Wrapping every Temporal ``Payload`` in ``AesGcmPayloadCodec`` keeps those payloads
encrypted at rest with a fresh 96-bit random nonce per payload and the key id bound as AEAD
associated data. Key rotation is supported via ``MESH_TEMPORAL_CODEC_KEY_ID`` (primary encryption
key) and ``MESH_TEMPORAL_CODEC_LEGACY_KEYS`` (comma-separated ``id:key`` pairs kept for decrypting
in-flight histories). Outside ``MESH_ENV=local|test``, ``MESH_TEMPORAL_CODEC_KEY`` is mandatory.
"""

import base64
import os
import re
from collections.abc import Mapping, Sequence
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from google.protobuf.message import DecodeError
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec

from a2a_mesh.security.environment import TEST_ENVIRONMENTS, mesh_env

__all__ = [
    "CODEC_KEY_ENV",
    "CODEC_KEY_ID_ENV",
    "CODEC_LEGACY_KEYS_ENV",
    "ENCRYPTED_ENCODING",
    "KEY_ID_METADATA_KEY",
    "AesGcmPayloadCodec",
    "codec_from_env",
    "parse_codec_key",
]

CODEC_KEY_ENV: Final = "MESH_TEMPORAL_CODEC_KEY"
CODEC_KEY_ID_ENV: Final = "MESH_TEMPORAL_CODEC_KEY_ID"
CODEC_LEGACY_KEYS_ENV: Final = "MESH_TEMPORAL_CODEC_LEGACY_KEYS"
ENCODING_METADATA_KEY: Final = "encoding"
ENCRYPTED_ENCODING: Final = b"binary/encrypted"
KEY_ID_METADATA_KEY: Final = "encryption-key-id"
_KEY_BYTES: Final = 32
_NONCE_BYTES: Final = 12
_TAG_BYTES: Final = 16
_HEX_64: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_KEY_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def parse_codec_key(raw: str) -> bytes:
    """Decode a 256-bit key from 64 hex chars or base64url (with or without padding)."""
    cleaned = raw.strip()
    if _HEX_64.fullmatch(cleaned):
        return bytes.fromhex(cleaned)
    if not cleaned:
        raise ValueError("Temporal codec key must be non-empty")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise ValueError("Temporal codec key must be 64 hex chars or 32-byte base64url") from None
    if len(decoded) != _KEY_BYTES:
        raise ValueError("Temporal codec key must decode to exactly 32 bytes (AES-256)")
    return decoded


def _validate_key_id(key_id: str) -> str:
    if not _KEY_ID_PATTERN.fullmatch(key_id):
        raise ValueError("Temporal codec key id must match ^[A-Za-z0-9._-]{1,64}$")
    return key_id


def _validate_key_bytes(key: bytes) -> bytes:
    if len(key) != _KEY_BYTES:
        raise ValueError("Temporal codec key must be exactly 32 bytes (AES-256)")
    return key


class AesGcmPayloadCodec(PayloadCodec):
    """Encrypts and decrypts Temporal ``Payload`` objects with AES-256-GCM."""

    def __init__(
        self,
        key_id: str,
        key: bytes,
        *,
        decryption_keys: Mapping[str, bytes] | None = None,
        allow_plaintext_fallback: bool = False,
    ) -> None:
        self._key_id = _validate_key_id(key_id)
        self._key_id_bytes = self._key_id.encode("ascii")
        ciphers: dict[str, AESGCM] = {}
        for legacy_id, legacy_key in (decryption_keys or {}).items():
            valid_id = _validate_key_id(legacy_id)
            ciphers[valid_id] = AESGCM(_validate_key_bytes(legacy_key))
        ciphers[self._key_id] = AESGCM(_validate_key_bytes(key))
        self._ciphers = ciphers
        self._primary_cipher = ciphers[self._key_id]
        self._allow_plaintext_fallback = allow_plaintext_fallback

    @property
    def key_id(self) -> str:
        return self._key_id

    @property
    def known_key_ids(self) -> frozenset[str]:
        return frozenset(self._ciphers)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        encoded: list[Payload] = []
        for payload in payloads:
            nonce = os.urandom(_NONCE_BYTES)
            ciphertext = self._primary_cipher.encrypt(
                nonce, payload.SerializeToString(), self._key_id_bytes
            )
            encoded.append(
                Payload(
                    metadata={
                        ENCODING_METADATA_KEY: ENCRYPTED_ENCODING,
                        KEY_ID_METADATA_KEY: self._key_id_bytes,
                    },
                    data=nonce + ciphertext,
                )
            )
        return encoded

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        decoded: list[Payload] = []
        for payload in payloads:
            encoding = payload.metadata.get(ENCODING_METADATA_KEY)
            if encoding != ENCRYPTED_ENCODING:
                if self._allow_plaintext_fallback:
                    decoded.append(payload)
                    continue
                raise ValueError("unencrypted Temporal payload rejected by active codec")
            raw_kid = payload.metadata.get(KEY_ID_METADATA_KEY)
            if not raw_kid:
                raise ValueError("encrypted Temporal payload missing key id")
            try:
                kid = raw_kid.decode("ascii")
            except UnicodeDecodeError:
                raise ValueError("encrypted Temporal payload has non-ASCII key id") from None
            cipher = self._ciphers.get(kid)
            if cipher is None:
                raise ValueError(f"unknown Temporal codec key id: {kid}")
            if len(payload.data) < _NONCE_BYTES + _TAG_BYTES:
                raise ValueError("encrypted Temporal payload is truncated")
            nonce = payload.data[:_NONCE_BYTES]
            ciphertext = payload.data[_NONCE_BYTES:]
            try:
                plaintext = cipher.decrypt(nonce, ciphertext, raw_kid)
            except InvalidTag:
                raise ValueError("Temporal payload authentication failed") from None
            restored = Payload()
            try:
                restored.ParseFromString(plaintext)
            except DecodeError:
                raise ValueError("decrypted Temporal payload is malformed") from None
            decoded.append(restored)
        return decoded


def codec_from_env(env: Mapping[str, str] | None = None) -> AesGcmPayloadCodec | None:
    """Build ``AesGcmPayloadCodec`` from env; mandatory outside ``MESH_ENV=local|test``."""
    values = os.environ if env is None else env
    raw_primary = (values.get(CODEC_KEY_ENV) or "").strip()
    if not raw_primary:
        if mesh_env(values) not in TEST_ENVIRONMENTS:
            raise ValueError(f"{CODEC_KEY_ENV} is required outside local or test")
        return None
    key_id = (values.get(CODEC_KEY_ID_ENV) or "k1").strip()
    primary_key = parse_codec_key(raw_primary)
    legacy_raw = (values.get(CODEC_LEGACY_KEYS_ENV) or "").strip()
    legacy: dict[str, bytes] = {}
    if legacy_raw:
        for entry in legacy_raw.split(","):
            piece = entry.strip()
            if not piece:
                continue
            if ":" not in piece:
                raise ValueError(f"{CODEC_LEGACY_KEYS_ENV} entries must have id:key format")
            legacy_id, legacy_key_raw = piece.split(":", 1)
            valid_id = _validate_key_id(legacy_id.strip())
            if valid_id in legacy or valid_id == key_id:
                raise ValueError(f"duplicate Temporal codec key id: {valid_id}")
            legacy[valid_id] = parse_codec_key(legacy_key_raw)
    return AesGcmPayloadCodec(key_id, primary_key, decryption_keys=legacy)
