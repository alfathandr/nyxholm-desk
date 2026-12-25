"""Official Exness Trading API Ed25519 request signing (EXN-* headers, sign_version=1).

Conforms strictly to https://www.exness-api.com/authentication/request-signing:
- EXN-DATA is base64url (no '=' padding) of compact UTF-8 JSON.
- EXN-SIGN is base64url (no '=' padding) of Ed25519 signature over the DECODED EXN-DATA bytes.
- body_hash is base64url (no '=' padding) of SHA-256 over the exact transmitted body bytes.
- Signed GET requests MUST include EXN-IDEMPOTENCY-KEY with an empty value ("").
- Mutating requests (POST/PATCH/DELETE) MUST include a non-empty EXN-IDEMPOTENCY-KEY.
- Query strings are signed verbatim; duplicate query keys are rejected before signing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qsl, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

EMPTY_BODY_SHA256_B64URL = "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"
_HEX_128_RE = re.compile(r"^[0-9a-fA-F]{128}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def b64url_nopad(raw: bytes) -> str:
    """Encode raw bytes using URL-safe Base64 without '=' padding."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def load_ed25519_private_key(key_text: str) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from Exness 128-hex key text, 64-hex seed, or PKCS#8 PEM."""
    text = key_text.strip()
    if not text:
        raise ValueError("Exness private key is empty")

    if text.startswith("-----BEGIN "):
        loaded = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("PEM private key must be Ed25519")
        return loaded

    if _HEX_128_RE.match(text):
        raw = bytes.fromhex(text)
        seed, pub_expected = raw[:32], raw[32:]
        key = Ed25519PrivateKey.from_private_bytes(seed)
        pub_actual = key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if pub_actual != pub_expected:
            raise ValueError("Exness 128-hex private key public half does not match seed")
        return key

    if _HEX_64_RE.match(text):
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text))

    raise ValueError("Expected 128-char hex Ed25519 key, 64-char hex seed, or PKCS#8 PEM")


def _validate_path_and_query(path_with_query: str) -> None:
    if not path_with_query.startswith("/"):
        raise ValueError("Signed path must start with '/' and must not be a full URL")
    parsed = urlsplit(path_with_query)
    if parsed.scheme or parsed.netloc:
        raise ValueError("Signed path must not contain scheme or host")
    if parsed.query:
        seen: set[str] = set()
        for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if k in seen:
                raise ValueError(f"Duplicate query parameter not allowed by Exness API: {k}")
            seen.add(k)


def build_signed_headers(
    *,
    api_key: str,
    private_key: Ed25519PrivateKey,
    method: str,
    path_with_query: str,
    body: bytes = b"",
    idempotency_key: str = "",
    timestamp_ms: int | None = None,
) -> dict[str, str]:
    """Build signed EXN-* HTTP/WebSocket handshake headers for one Exness request."""
    if not api_key:
        raise ValueError("api_key is required")
    verb = method.upper()
    _validate_path_and_query(path_with_query)

    if verb == "GET" and idempotency_key != "":
        raise ValueError("Signed GET requests must use an empty EXN-IDEMPOTENCY-KEY")
    if verb in _MUTATING_METHODS and not idempotency_key:
        raise ValueError(f"Mutating {verb} requests require a non-empty EXN-IDEMPOTENCY-KEY")

    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    body_hash = (
        EMPTY_BODY_SHA256_B64URL if len(body) == 0 else b64url_nopad(hashlib.sha256(body).digest())
    )
    payload = {
        "api_key": api_key,
        "idempotency_key": idempotency_key,
        "timestamp": ts,
        "sign_version": 1,
        "method": verb,
        "path": path_with_query,
        "body_hash": body_hash,
    }
    # Serialize once: EXN-SIGN signs these exact decoded UTF-8 bytes.
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = private_key.sign(payload_bytes)

    return {
        "EXN-API-KEY": api_key,
        "EXN-IDEMPOTENCY-KEY": idempotency_key,
        "EXN-TIMESTAMP": str(ts),
        "EXN-SIGN-VERSION": "1",
        "EXN-DATA": b64url_nopad(payload_bytes),
        "EXN-SIGN": b64url_nopad(signature),
    }
