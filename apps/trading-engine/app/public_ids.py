"""Opaque ids for guests: HMAC-SHA256 of the internal id with a server-side key.

The key is a secret file like every other secret of this repo (``*_FILE`` variable, optional).
Without that variable the engine creates its own key once in the data directory (mode 0600), so the
ids stay stable across restarts and nothing has to be configured.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import logging
import os
import secrets
import tempfile
from pathlib import Path

logger = logging.getLogger("nyxholm.trading.public_ids")

KEY_FILE_NAME = "public_id.key"
_KEY_BYTES = 32
_ID_HEX = 16


def _decode(raw: str) -> bytes | None:
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        return None
    return key if len(key) >= _KEY_BYTES else None


def _read(path: Path) -> bytes | None:
    return _decode(path.read_text(encoding="utf-8"))


def load_or_create_key(data_dir: Path, configured: str = "") -> bytes:
    """``configured`` (base64, 32+ bytes) wins, else the key file in ``data_dir``."""
    if configured:
        key = _decode(configured)
        if key is not None:
            return key
        logger.warning("TRADING_PUBLIC_ID_KEY_FILE is not base64 of 32+ bytes; using the own key")
    path = data_dir / KEY_FILE_NAME
    fresh = secrets.token_bytes(_KEY_BYTES)
    try:
        if path.exists():
            key = _read(path)
            if key is not None:
                return key
            logger.warning("Public id key file is damaged; writing a new one")
            path.unlink()
        # Written aside and linked in place: a reader never sees a half-written key, and the
        # first writer wins. mkstemp creates the file with mode 0600.
        fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".public_id.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(base64.b64encode(fresh))
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
        return _read(path) or fresh
    except OSError as exc:
        # Ids then change at the next restart; they are still not guessable.
        logger.warning("Public id key not persisted (%s)", type(exc).__name__)
        return fresh


class PublicIds:
    def __init__(self, key: bytes) -> None:
        self._key = key

    def make(self, prefix: str, *parts: object) -> str:
        msg = "\x1f".join((prefix, *(str(p) for p in parts))).encode()
        return f"{prefix}_{hmac.new(self._key, msg, hashlib.sha256).hexdigest()[:_ID_HEX]}"
