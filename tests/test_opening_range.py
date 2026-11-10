from datetime import datetime, time, timedelta, timezone

import pytest

from src.models import SignalAction, Tick
from src.strategies.opening_range import OpeningRangeBreakout

# 2026-11-10 09:10 KST
T0 = datetime(2026, 11, 10, 0, 10, tzinfo=timezone.utc)


def feed(strategy, points, symbol="005930"):
    """points: (minutes after 09:10 KST, price) -> list of actions."""
    return [strategy.on_tick(Tick(symbol, p, 1, T0 + timedelta(minutes=m))).action
            for m, p in points]


B, S, H = SignalAction.BUY, SignalAction.SELL, SignalAction.HOLD
RANGE = [(0, 10_000), (5, 10_200), (10, 9_900)]  # 09:10-09:20: high 10,200, low 9,900


def test_breakout_entry_stop_and_single_trade_per_day():
    orb = OpeningRangeBreakout()
    actions = feed(orb, RANGE + [(15, 10_150), (25, 10_250), (30, 10_100), (35, 9_900),
                                 (40, 10_300)])
    # 09:25 inside range (no trade), 09:35 breakout, 09:40 hold, 09:45 stop at range low,
    # 09:50 second breakout ignored
    assert actions == [H, H, H, H, B, H, S, H]


def test_ticks_inside_range_window_never_trade():
    orb = OpeningRangeBreakout(range_end=time(9, 30))
    actions = feed(orb, RANGE + [(15, 11_000)])  # 09:25 jump is still range building
    assert actions == [H, H, H, H]


def test_target_take_profit():
    orb = OpeningRangeBreakout(target_r=1.0)  # range 300 -> target entry + 300
    actions = feed(orb, RANGE + [(25, 10_250), (30, 10_500), (35, 10_550)])
    assert actions == [H, H, H, B, H, S]


def test_breakout_buffer_ticks():
    orb = OpeningRangeBreakout(breakout_ticks=10)  # tick size 10 at 10,200 -> trigger 10,300
    actions = feed(orb, RANGE + [(25, 10_300), (30, 10_350)])
    assert actions == [H, H, H, H, B]


def test_range_width_filters():
    narrow = OpeningRangeBreakout(min_range_pct=5.0)   # range is ~3%
    assert B not in feed(narrow, RANGE + [(25, 10_300)])
    wide = OpeningRangeBreakout(max_range_pct=1.0)
    assert B not in feed(wide, RANGE + [(25, 10_300)])


def test_symbol_first_seen_after_range_end_is_skipped():
    orb = OpeningRangeBreakout()
    assert feed(orb, [(25, 10_000), (30, 10_500)]) == [H, H]


def test_state_resets_next_day():
    orb = OpeningRangeBreakout()
    feed(orb, RANGE + [(25, 10_250), (30, 9_800)])  # day 1: trade + stop
    next_day = [(m + 24 * 60, p) for m, p in RANGE + [(25, 10_250)]]
    assert feed(orb, next_day)[-1] == B


def test_validation():
    with pytest.raises(ValueError):
        OpeningRangeBreakout(breakout_ticks=-1)
    with pytest.raises(ValueError):
        OpeningRangeBreakout(target_r=0)
    with pytest.raises(ValueError):
        OpeningRangeBreakout(min_range_pct=2, max_range_pct=1)
