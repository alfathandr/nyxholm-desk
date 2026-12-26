"""Stdlib-only container healthcheck: the supervisor finished a round recently.

One engine that is down does not make the container unhealthy, because restarting the container
would take the engines of everybody else down with it.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from app.supervisor import HEARTBEAT

MAX_AGE_SECONDS = 120


def main() -> int:
    beat = Path(os.environ.get("TRADING_DATA_DIR") or "/data") / HEARTBEAT
    try:
        return 0 if time.time() - beat.stat().st_mtime < MAX_AGE_SECONDS else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
