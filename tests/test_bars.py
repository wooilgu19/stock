from datetime import datetime, timedelta, timezone

import pytest

from src.models import Signal, SignalAction, Tick
from src.strategies.bars import BarStrategy

T0 = datetime(2026, 11, 10, 0, 10, tzinfo=timezone.utc)  # 09:10 KST, minute boundary


class Recorder:
    """Inner strategy that records bar ticks and buys on a chosen bar close."""

    strategy_id = "rec"

    def __init__(self, buy_on_close=None):
        self.seen = []
        self.buy_on_close = buy_on_close

    def on_tick(self, tick):
        self.seen.append(tick)
        action = SignalAction.BUY if tick.price == self.buy_on_close else SignalAction.HOLD
        return Signal(tick.symbol, action, 0.7 if action != SignalAction.HOLD else 0.0,
                      tick.price, self.strategy_id, tick.timestamp)


def t(price, seconds, symbol="005930", volume=1):
    return Tick(symbol, price, volume, T0 + timedelta(seconds=seconds))


def test_inner_sees_one_tick_per_completed_bar_with_close_and_volume():
    inner = Recorder()
    bars = BarStrategy(inner, bar_seconds=60)
    for tick in [t(100, 0, volume=2), t(101, 30, volume=3), t(102, 59), t(103, 60), t(104, 125)]:
        bars.on_tick(tick)

    assert [(b.price, b.volume) for b in inner.seen] == [(102, 6), (103, 1)]
    assert inner.seen[0].timestamp == T0 + timedelta(seconds=60)  # stamped at bar end


def test_signal_is_acted_on_at_next_tick_price_not_bar_close():
    bars = BarStrategy(Recorder(buy_on_close=102), bar_seconds=60)
    assert bars.on_tick(t(100, 0)).action == SignalAction.HOLD
    assert bars.on_tick(t(102, 50)).action == SignalAction.HOLD

    signal = bars.on_tick(t(105, 61))

    assert signal.action == SignalAction.BUY
    assert signal.price == 105
    assert signal.timestamp == T0 + timedelta(seconds=61)
    assert signal.strategy_id == "rec-60s"


def test_symbols_have_independent_bars():
    inner = Recorder()
    bars = BarStrategy(inner, bar_seconds=60)
    bars.on_tick(t(100, 0, symbol="A"))
    bars.on_tick(t(200, 10, symbol="B"))
    bars.on_tick(t(201, 70, symbol="B"))

    assert [(b.symbol, b.price) for b in inner.seen] == [("B", 200)]


def test_bar_seconds_must_be_positive():
    with pytest.raises(ValueError):
        BarStrategy(Recorder(), bar_seconds=0)
