"""Which build is running: commit and build time baked into the image (Dockerfile ARGs).

Operators compare this over a plain GET after a deploy; "unknown" means the image was built
without the build args (local run, tests).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

_WIB = timezone(timedelta(hours=7))


def build_info() -> dict[str, Any]:
    commit = os.environ.get("GIT_COMMIT", "").strip() or "unknown"
    built = os.environ.get("BUILD_TIME", "").strip()
    out: dict[str, Any] = {"commit": commit, "builtAt": None, "builtAtWib": None}
    if built:
        try:
            dt = datetime.fromisoformat(built.replace("Z", "+00:00"))
        except ValueError:
            return out
        dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        out["builtAt"] = dt.astimezone(UTC).isoformat()
        out["builtAtWib"] = dt.astimezone(_WIB).isoformat()
    return out
