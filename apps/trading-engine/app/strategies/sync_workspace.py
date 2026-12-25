"""Sync strategy Markdown from a workspace folder into the engine's strategy store.

Usage (inside the trading-engine container; dry run unless ``--apply``)::

    python -m app.strategies.sync_workspace /path/to/workspace/strategies
    python -m app.strategies.sync_workspace /path/to/workspace/strategies --apply

The folder uses the seed layout: ``general/general-core.md`` and
``profiles/exness-{standard-cent,standard,pro,raw-spread,zero}.md``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from app.ledger.store import TradingStore
from app.strategies.store import StrategyStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path, help="strategies folder (general/ and profiles/)")
    parser.add_argument("--apply", action="store_true", help="import changed documents")
    parser.add_argument("--db", type=Path, default=None, help="trading.db (default: settings)")
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        print(f"folder tidak ditemukan: {args.root}", file=sys.stderr)
        return 2
    db = args.db or Path(os.environ.get("TRADING_DATA_DIR", "/data")) / "trading.db"
    report = StrategyStore(TradingStore(db)).sync_from_dir(args.root, apply=args.apply)
    print(json.dumps({"apply": args.apply, "documents": report}, indent=2))
    return 1 if any(r["status"] == "invalid" for r in report) else 0


if __name__ == "__main__":
    raise SystemExit(main())
