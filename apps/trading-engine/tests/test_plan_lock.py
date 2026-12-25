from __future__ import annotations

from app.bot.autopilot_context import (
    PLAN_LOCK_TTL_SECONDS,
    active_plan_lock_context,
    apply_plan_lock,
    build_prompts,
    extract_cycle_plan_visuals,
)

NOW = 1_800_000_000.0


def _buy(trigger: float, **extra: object) -> dict[str, object]:
    return {
        "side": "buy",
        "priority": "primary",
        "kind": "pullback_bounce",
        "label": "BUY Pantulan",
        "confirmTf": "M5",
        "trigger": trigger,
        "sl": trigger - 4,
        "tp": trigger + 8,
        "invalidation": trigger - 3,
        **extra,
    }


def test_first_cycle_locks_new_plans() -> None:
    plans, notes = apply_plan_lock([_buy(3630.0)], [], price=3632.0, now_ts=NOW)
    assert plans[0]["lockedAtTs"] == NOW
    assert "locked" not in plans[0]
    assert notes == []


def test_shifted_valid_plan_keeps_original_levels() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - 120)]
    plans, notes = apply_plan_lock([_buy(3631.5)], locked, price=3632.0, now_ts=NOW)
    assert plans[0]["trigger"] == 3630.0
    assert plans[0]["sl"] == 3626.0
    assert plans[0]["locked"] is True
    assert plans[0]["lockedAtTs"] == NOW - 120
    assert any("Plan Lock BUY" in n for n in notes)


def test_same_level_within_tolerance_keeps_timer() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - 60)]
    plans, notes = apply_plan_lock([_buy(3630.2)], locked, price=3632.0, now_ts=NOW)
    assert plans[0]["trigger"] == 3630.2
    assert plans[0]["lockedAtTs"] == NOW - 60
    assert notes == []


def test_invalidated_lock_is_released() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - 60)]
    plans, notes = apply_plan_lock([_buy(3624.0)], locked, price=3626.5, now_ts=NOW)
    assert plans[0]["trigger"] == 3624.0
    assert plans[0]["lockedAtTs"] == NOW
    assert any("invalidasi" in n for n in notes)


def test_drifted_lock_is_released() -> None:
    locked = [dict(_buy(3630.0, invalidation=3600.0), lockedAtTs=NOW - 60)]
    plans, notes = apply_plan_lock([_buy(3636.0)], locked, price=3635.0, now_ts=NOW)
    assert plans[0]["trigger"] == 3636.0
    assert any("menjauh" in n for n in notes)


def test_expired_lock_is_released() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - PLAN_LOCK_TTL_SECONDS - 1)]
    plans, notes = apply_plan_lock([_buy(3631.5)], locked, price=3632.0, now_ts=NOW)
    assert plans[0]["trigger"] == 3631.5
    assert any("kedaluwarsa" in n for n in notes)


def test_replace_lock_overrides() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - 60)]
    plans, notes = apply_plan_lock(
        [_buy(3631.5, replaceLock=True)], locked, price=3632.0, now_ts=NOW
    )
    assert plans[0]["trigger"] == 3631.5
    assert "replaceLock" not in plans[0]
    assert plans[0]["lockedAtTs"] == NOW
    assert any("diganti" in n for n in notes)


def test_new_side_and_no_plan_pass_through() -> None:
    locked = [dict(_buy(3630.0), lockedAtTs=NOW - 60)]
    sell = {"side": "sell", "kind": "breakout", "trigger": 3628.0, "priority": "primary"}
    plans, _ = apply_plan_lock([sell], locked, price=3632.0, now_ts=NOW)
    assert plans[0]["side"] == "sell"
    plans, _ = apply_plan_lock([], locked, price=3632.0, now_ts=NOW)
    assert plans == []


def test_active_plan_lock_context_filters_invalid() -> None:
    locked = [
        dict(_buy(3630.0), lockedAtTs=NOW - 90),
        dict(
            {"side": "sell", "trigger": 3650.0, "invalidation": 3655.0},
            lockedAtTs=NOW - 90,
        ),
    ]
    ctx = active_plan_lock_context(locked, price=3632.0, now_ts=NOW)
    assert len(ctx) == 1
    assert ctx[0]["side"] == "buy"
    assert ctx[0]["lockedForSeconds"] == 90
    assert ctx[0]["distanceFromPriceUsd"] == 2.0
    assert active_plan_lock_context(locked, price=None, now_ts=NOW) == []


def test_extract_preserves_replace_lock_flag() -> None:
    raw = (
        '{"planVisuals": [{"side": "buy", "priority": "primary", "kind": "pullback_bounce",'
        ' "trigger": 3630.0, "replaceLock": true}]}'
    )
    plans = extract_cycle_plan_visuals(raw, "", [])
    assert plans[0]["replaceLock"] is True


def test_prompt_mentions_plan_lock() -> None:
    import inspect

    assert "activePlanLock" in inspect.getsource(build_prompts)
