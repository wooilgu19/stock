"""Opening-range breakout (ORB): one long trade per symbol per day at most.

The high/low of every tick seen before ``range_end`` (KST) form the opening
range.  After that, the first tick strictly above ``high + breakout_ticks``
KRX tick steps is a BUY.  The position is then closed (SELL) when price
falls to the stop (the range low) or reaches the target
(``entry + target_r * range size``, if set); otherwise the caller's
end-of-day flatten closes it.

The point is to trade rarely and only on large moves: a round trip costs
about 0.235% (see src/backtest.py), which every tick- and bar-level
moving-average variant failed to beat (docs/process.md, 11/10).

Note: recordings start around 09:06 KST because the screener runs at
09:05, so a 09:30 range actually covers 09:06-09:30.

The strategy assumes its own BUY was filled.  If a broker or risk gate
rejects the entry it will still emit the exit SELL, which a portfolio
without the shares ignores.
"""

from dataclasses import dataclass
from datetime import date, time
from zoneinfo import ZoneInfo

from src.backtest import krx_tick_size
from src.models import Signal, SignalAction, Tick

KST = ZoneInfo("Asia/Seoul")


@dataclass
class _SymbolState:
    day: date
    high: float
    low: float
    entry: float | None = None
    done: bool = False   # one trade per symbol per day


class OpeningRangeBreakout:
    def __init__(self, range_end: time = time(9, 30), breakout_ticks: int = 0,
                 target_r: float | None = None, min_range_pct: float = 0.0,
                 max_range_pct: float | None = None, strength: float = 0.8,
                 strategy_id: str = "orb") -> None:
        if breakout_ticks < 0:
            raise ValueError("breakout_ticks cannot be negative")
        if target_r is not None and target_r <= 0:
            raise ValueError("target_r must be positive")
        if min_range_pct < 0 or (max_range_pct is not None and max_range_pct <= min_range_pct):
            raise ValueError("range filter must satisfy 0 <= min < max")
        if not 0 < strength <= 1:
            raise ValueError("strength must be in (0, 1]")
        self.range_end = range_end
        self.breakout_ticks = breakout_ticks
        self.target_r = target_r
        self.min_range_pct = min_range_pct
        self.max_range_pct = max_range_pct
        self.strength = strength
        self.strategy_id = strategy_id
        self._state: dict[str, _SymbolState] = {}

    def _signal(self, tick: Tick, action: SignalAction) -> Signal:
        strength = self.strength if action != SignalAction.HOLD else 0.0
        return Signal(tick.symbol, action, strength, tick.price, self.strategy_id, tick.timestamp)

    def _range_ok(self, state: _SymbolState) -> bool:
        width_pct = (state.high - state.low) / state.low * 100
        if width_pct < self.min_range_pct:
            return False
        return self.max_range_pct is None or width_pct <= self.max_range_pct

    def on_tick(self, tick: Tick) -> Signal:
        local = tick.timestamp.astimezone(KST)
        state = self._state.get(tick.symbol)
        if state is None or state.day != local.date():
            state = self._state[tick.symbol] = _SymbolState(local.date(), tick.price, tick.price)
            # First seen after the range closed: no opening range, no trade.
            state.done = local.time() >= self.range_end

        if local.time() < self.range_end:
            state.high = max(state.high, tick.price)
            state.low = min(state.low, tick.price)
            return self._signal(tick, SignalAction.HOLD)

        if state.entry is not None:
            stop_hit = tick.price <= state.low
            target_hit = (self.target_r is not None and
                          tick.price >= state.entry + self.target_r * (state.high - state.low))
            if stop_hit or target_hit:
                state.entry = None
                state.done = True
                return self._signal(tick, SignalAction.SELL)
            return self._signal(tick, SignalAction.HOLD)

        trigger = state.high + self.breakout_ticks * krx_tick_size(state.high)
        if not state.done and tick.price > trigger and self._range_ok(state):
            state.entry = tick.price
            return self._signal(tick, SignalAction.BUY)
        return self._signal(tick, SignalAction.HOLD)
