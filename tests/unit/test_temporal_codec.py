"""Unit tests for the AES-256-GCM Temporal PayloadCodec and key rotation."""

import base64
import dataclasses
import os

import pytest
from temporalio.api.common.v1 import Payload
from temporalio.converter import DataConverter

from a2a_mesh.security.temporal_codec import (
    CODEC_KEY_ENV,
    CODEC_KEY_ID_ENV,
    CODEC_LEGACY_KEYS_ENV,
    ENCRYPTED_ENCODING,
    KEY_ID_METADATA_KEY,
    AesGcmPayloadCodec,
    codec_from_env,
    parse_codec_key,
)


def _sample_payload(text: str = '{"incident_id":"R1-secret-123"}') -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=text.encode("utf-8"))


@pytest.mark.anyio
async def test_aes_gcm_round_trip_encrypts_with_unique_nonces_and_supports_rotation() -> None:
    key1 = os.urandom(32)
    key2 = os.urandom(32)
    codec_v1 = AesGcmPayloadCodec("k1", key1)
    assert codec_v1.key_id == "k1"
    assert codec_v1.known_key_ids == frozenset({"k1"})

    raw = _sample_payload()
    enc_a = await codec_v1.encode([raw])
    enc_b = await codec_v1.encode([raw])
    assert enc_a[0].metadata["encoding"] == ENCRYPTED_ENCODING
    assert enc_a[0].metadata[KEY_ID_METADATA_KEY] == b"k1"
    assert b"R1-secret-123" not in enc_a[0].data
    # Fresh 96-bit random nonce every encryption => distinct ciphertexts.
    assert enc_a[0].data[:12] != enc_b[0].data[:12]
    assert enc_a[0].data != enc_b[0].data

    assert await codec_v1.decode(enc_a) == [raw]

    # Key rotation: codec_v2 encrypts with k2 and still decrypts k1.
    codec_v2 = AesGcmPayloadCodec("k2", key2, decryption_keys={"k1": key1})
    assert codec_v2.known_key_ids == frozenset({"k1", "k2"})
    assert await codec_v2.decode(enc_a) == [raw]
    enc_v2 = await codec_v2.encode([raw])
    assert enc_v2[0].metadata[KEY_ID_METADATA_KEY] == b"k2"
    assert await codec_v2.decode(enc_v2) == [raw]

    # Integration with Temporal DataConverter.
    converter = dataclasses.replace(DataConverter.default, payload_codec=codec_v2)
    wire = await converter.encode([{"approval_token": "eyJ-secret", "lines": ["R1"]}])
    assert wire[0].metadata["encoding"] == ENCRYPTED_ENCODING
    assert b"eyJ-secret" not in wire[0].data
    assert await converter.decode(wire) == [{"approval_token": "eyJ-secret", "lines": ["R1"]}]


@pytest.mark.anyio
async def test_aes_gcm_decode_fails_closed_on_tampering_and_plaintext() -> None:
    key1 = os.urandom(32)
    key2 = os.urandom(32)
    codec = AesGcmPayloadCodec("k1", key1)
    raw = _sample_payload()
    (encrypted,) = await codec.encode([raw])

    # Unencrypted payload rejected by default; allowed only with explicit fallback.
    with pytest.raises(ValueError, match="unencrypted"):
        await codec.decode([raw])
    fallback = AesGcmPayloadCodec("k1", key1, allow_plaintext_fallback=True)
    assert await fallback.decode([raw]) == [raw]

    # Missing key id.
    no_kid = Payload(metadata={"encoding": ENCRYPTED_ENCODING}, data=encrypted.data)
    with pytest.raises(ValueError, match="missing key id"):
        await codec.decode([no_kid])

    # Non-ASCII key id.
    bad_kid = Payload(
        metadata={"encoding": ENCRYPTED_ENCODING, KEY_ID_METADATA_KEY: b"\xff\xfe"},
        data=encrypted.data,
    )
    with pytest.raises(ValueError, match="non-ASCII"):
        await codec.decode([bad_kid])

    # Unknown key id.
    unknown_kid = Payload(
        metadata={"encoding": ENCRYPTED_ENCODING, KEY_ID_METADATA_KEY: b"k99"},
        data=encrypted.data,
    )
    with pytest.raises(ValueError, match="unknown Temporal codec key id"):
        await codec.decode([unknown_kid])

    # Truncated payload.
    truncated = Payload(
        metadata=dict(encrypted.metadata),
        data=encrypted.data[:10],
    )
    with pytest.raises(ValueError, match="truncated"):
        await codec.decode([truncated])

    # Bit flip in ciphertext / authentication tag.
    mutated = bytearray(encrypted.data)
    mutated[-1] ^= 0x01
    tampered = Payload(metadata=dict(encrypted.metadata), data=bytes(mutated))
    with pytest.raises(ValueError, match="authentication failed"):
        await codec.decode([tampered])

    # Wrong key under same key id.
    wrong_key = AesGcmPayloadCodec("k1", key2)
    with pytest.raises(ValueError, match="authentication failed"):
        await wrong_key.decode([encrypted])

    # Metadata key-id swap (AAD mismatch) even when both keys are known.
    swapped = Payload(
        metadata={"encoding": ENCRYPTED_ENCODING, KEY_ID_METADATA_KEY: b"k2"},
        data=encrypted.data,
    )
    both = AesGcmPayloadCodec("k2", key1, decryption_keys={"k1": key1})
    with pytest.raises(ValueError, match="authentication failed"):
        await both.decode([swapped])


def test_key_parsing_and_codec_from_env() -> None:
    raw = os.urandom(32)
    hex_key = raw.hex()
    b64_padded = base64.urlsafe_b64encode(raw).decode("ascii")
    b64_unpadded = b64_padded.rstrip("=")
    assert parse_codec_key(hex_key) == raw
    assert parse_codec_key(b64_padded) == raw
    assert parse_codec_key(b64_unpadded) == raw

    for bad in ("", "not-a-key!", "ab" * 16, base64.urlsafe_b64encode(b"short").decode("ascii")):
        with pytest.raises(ValueError, match="Temporal codec key"):
            parse_codec_key(bad)

    with pytest.raises(ValueError, match="32 bytes"):
        AesGcmPayloadCodec("k1", b"short")
    with pytest.raises(ValueError, match="key id"):
        AesGcmPayloadCodec("bad/key", raw)

    # Production requires MESH_TEMPORAL_CODEC_KEY; local/test allows omitting it.
    with pytest.raises(ValueError, match=CODEC_KEY_ENV):
        codec_from_env({})
    assert codec_from_env({"MESH_ENV": "test"}) is None
    assert codec_from_env({"MESH_ENV": "local"}) is None

    legacy_key = os.urandom(32).hex()
    codec = codec_from_env(
        {
            CODEC_KEY_ENV: hex_key,
            CODEC_KEY_ID_ENV: "k2",
            CODEC_LEGACY_KEYS_ENV: f"k1:{legacy_key},",
        }
    )
    assert codec is not None
    assert codec.key_id == "k2"
    assert codec.known_key_ids == frozenset({"k1", "k2"})

    with pytest.raises(ValueError, match="id:key"):
        codec_from_env({CODEC_KEY_ENV: hex_key, CODEC_LEGACY_KEYS_ENV: "missing-colon"})
    with pytest.raises(ValueError, match="duplicate"):
        codec_from_env({CODEC_KEY_ENV: hex_key, CODEC_LEGACY_KEYS_ENV: f"k1:{legacy_key}"})
