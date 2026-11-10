"""Run a tick strategy on time bars instead of raw ticks.

Tick-level crossovers mostly react to bid/ask bounce (the last trade price
flipping between the two sides), which costs about one tick per round trip.
``BarStrategy`` collapses ticks into fixed-length bars per symbol and feeds
the inner strategy one synthetic tick per *completed* bar (its close price,
summed volume, stamped at the bar's end).  The inner strategy's decision is
then acted on at the first tick of the next bar, so the returned signal
carries that tick's price and time -- the price we could actually trade at,
never the already-past bar close.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from src.models import Signal, SignalAction, Tick
from src.inference.worker import SignalPredictor

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass
class _Bar:
    start: datetime
    close: float
    volume: int


class BarStrategy:
    def __init__(self, inner: SignalPredictor, bar_seconds: int = 60,
                 strategy_id: str | None = None) -> None:
        if bar_seconds <= 0:
            raise ValueError("bar_seconds must be positive")
        self.inner = inner
        self.bar = timedelta(seconds=bar_seconds)
        inner_id = getattr(inner, "strategy_id", "strategy")
        self.strategy_id = strategy_id or f"{inner_id}-{bar_seconds}s"
        self._bars: dict[str, _Bar] = {}

    def _bar_start(self, when: datetime) -> datetime:
        return _EPOCH + ((when - _EPOCH) // self.bar) * self.bar

    def on_tick(self, tick: Tick) -> Signal:
        start = self._bar_start(tick.timestamp)
        current = self._bars.get(tick.symbol)
        signal = None
        if current is not None and start > current.start:
            closed = Tick(tick.symbol, current.close, current.volume, current.start + self.bar)
            inner_signal = self.inner.on_tick(closed)
            if inner_signal.action != SignalAction.HOLD:
                signal = Signal(tick.symbol, inner_signal.action, inner_signal.strength,
                                tick.price, self.strategy_id, tick.timestamp)
            current = None
        if current is None:
            self._bars[tick.symbol] = _Bar(start, tick.price, tick.volume)
        else:
            current.close = tick.price
            current.volume += tick.volume
        return signal or Signal(tick.symbol, SignalAction.HOLD, 0.0, tick.price,
                                self.strategy_id, tick.timestamp)
