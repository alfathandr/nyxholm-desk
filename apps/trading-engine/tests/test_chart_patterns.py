"""The Python copy of the chart's patterns gives what the chart gives."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pybots import chart_patterns as cp
from app.pybots.indicators import Bar

CASES = json.loads((Path(__file__).parent / "fixtures/chart_patterns.json").read_text())
STATE = {"open": "open", "be": "be", "tp": "tp", "sl": "sl", "even": "even", "expired": "expired"}


@pytest.mark.parametrize("case", CASES)
def test_the_same_patterns_grades_levels_and_outcomes_as_the_chart(case: dict) -> None:
    c = [Bar(*row) for row in case["candles"]]
    pivot = SimpleNamespace(**case["pivot"]) if case["pivot"] else None
    ctx, marked = cp.context_of(
        c, case["structures"], pivot,
        events=case["events"], spread=case["spread"], crypto=case["crypto"],
    )  # fmt: skip
    want = {r["at"]: r for r in case["rows"]}
    seen: Counter[str] = Counter()
    first = len(c) - 1 - 60  # the chart looks for shapes in the last 60 candles
    for at in range(1, len(c) - 2):
        found = cp.pick([*marked, *(cp.shapes_at(c, at, ctx) if at >= first else [])], at)
        row = want.pop(at, None)
        assert (found is None) == (row is None), at
        if found is None or row is None:
            continue
        g = cp.evaluate(c, found, ctx)
        assert (found.side, cp.NAME[found.kind]) == (row["side"], row["label"])
        assert (g.passed, g.grade, g.score, g.hard_fail) == (
            row["passed"], row["grade"], row["score"], row["hard"],
        ), at  # fmt: skip
        s = cp.setup_of(c, found, ctx.levels, case["spread"])
        assert (s is None) == (row["setup"] is None)
        if s is not None:
            for key in ("entry", "sl", "be", "tp"):
                assert getattr(s, key) == pytest.approx(row["setup"][key], abs=1e-9)
            state, _, end = cp.outcome_of(s, c[at + 2 :])
            assert (STATE[state], end) == (row["outcome"]["state"], row["outcome"]["end"])
        seen[g.grade] += 1
    assert not want
    assert seen
