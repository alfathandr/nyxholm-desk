"""Redaction of secrets and phone numbers in text and JSON-like payloads."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

REDACTED = "[disamarkan]"

_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "apikey",
        "apisecret",
        "secret",
        "token",
        "accesstoken",
        "refreshtoken",
        "bearertoken",
        "password",
        "passphrase",
        "authorization",
        "privatekey",
        "sessionsecret",
        "clientsecret",
        "signature",
        "cookie",
    }
)
_SECRET_SUFFIXES: tuple[str, ...] = (
    "apikey",
    "apisecret",
    "secret",
    "password",
    "privatekey",
    "token",  # sessionToken, authToken, idToken (bukan tokensIn/tokensOut)
)
_PHONE_KEY_PREFIXES: tuple[str, ...] = ("phone", "msisdn", "recipient", "whatsapp", "wanumber")
_PHONE_KEY_SUFFIXES: tuple[str, ...] = ("phone", "msisdn", "number", "recipient", "recipients")
# Titik di akhir kalimat tetap dianggap batas; titik yang diikuti angka (desimal) tidak.
_PHONE_RE = re.compile(r"(?<![\w.])\+?\d[\d\s-]{8,17}\d(?!\w|\.\d)")
# Nomor Indonesia di teks bebas, boleh dengan pemisah spasi atau tanda hubung
# (0812-3456-7890, +62 812 3456 7890). Angka setelah ``#`` adalah ID posisi/order, bukan telepon.
_ID_PHONE_RE = re.compile(
    r"(?<![\w.#])(?:\+?62[\s-]?|0)8\d{2,3}[\s-]?\d{3,4}[\s-]?\d{3,5}(?!\w|\.\d)"
)
# Kunci ID numerik: nilainya tidak pernah dimasking sebagai telepon (rahasia literal tetap dihapus).
_ID_KEYS: frozenset[str] = frozenset({"positionid", "orderid", "id", "dealid", "ticket"})
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}")
# Token sesi login Gateway (JWT) di teks bebas, sama dengan pola logx Gateway.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def is_secret_key(key: str) -> bool:
    k = _norm_key(key)
    return k in _SECRET_KEYS or k.endswith(_SECRET_SUFFIXES)


def _is_phone_key(key: str) -> bool:
    k = _norm_key(key)
    return k.startswith(_PHONE_KEY_PREFIXES) or k.endswith(_PHONE_KEY_SUFFIXES)


def mask_phone(value: str) -> str:
    """Mask a phone number, keeping the first 4 and last 2 digits (``+628********90``)."""
    digits = re.sub(r"\D", "", value)
    if len(digits) < 8:
        return REDACTED
    prefix = "+" if value.strip().startswith("+") else ""
    return f"{prefix}{digits[:4]}{'*' * (len(digits) - 6)}{digits[-2:]}"


def _mask_phone_string(text: str) -> str:
    def sub(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return mask_phone(m.group(0)) if 10 <= len(digits) <= 15 else m.group(0)

    return _PHONE_RE.sub(sub, text)


def is_id_key(key: str) -> bool:
    return _norm_key(key) in _ID_KEYS


def _scrub_text(text: str, literals: tuple[str, ...], *, mask_phones: bool = True) -> str:
    out = text
    for lit in literals:
        if lit and lit in out:
            out = out.replace(lit, REDACTED)
    out = _BEARER_RE.sub("Bearer " + REDACTED, out)
    out = _JWT_RE.sub(REDACTED, out)
    if not mask_phones:
        return out
    return _ID_PHONE_RE.sub(lambda m: mask_phone(m.group(0)), out)


def scrub_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Public text scrubber: literal secrets, Bearer, JWT, Indonesian phones."""
    return _scrub_text(text, tuple(s for s in secrets if s and len(s) >= 4))


def redact(value: Any, *, secrets: Iterable[str] = (), _key: str = "") -> Any:
    """Recursively drop secrets and mask phone numbers in a JSON-like structure."""
    literals = tuple(s for s in secrets if s and len(s) >= 4)
    return _redact(value, literals, _key)


def _redact(value: Any, literals: tuple[str, ...], key: str) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if is_secret_key(ks) and v not in (None, "", [], {}):
                out[ks] = REDACTED
            else:
                out[ks] = _redact(v, literals, ks)
        return out
    if isinstance(value, list | tuple):
        return [_redact(v, literals, key) for v in value]
    if isinstance(value, str):
        text = _scrub_text(value, literals, mask_phones=not (key and is_id_key(key)))
        if key and _is_phone_key(key):
            text = _mask_phone_string(text)
        return text
    if key and _is_phone_key(key) and isinstance(value, int) and len(str(abs(value))) >= 10:
        return mask_phone(str(value))
    return value
