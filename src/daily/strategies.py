"""Baseline daily swing strategies.  Every frame uses data up to the close of
its own row only (rolling windows end at that row); the backtester executes
at the next open, so nothing here may look forward."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.daily.backtest import Panel, Signals


def _crossed_above(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    return (a > b) & (a.shift(1) <= b.shift(1))


def trend_ma(fast: int = 20, slow: int = 60, momentum: int = 60):
    """Golden/dead cross of two simple moving averages of the close."""
    if not 0 < fast < slow:
        raise ValueError("need 0 < fast < slow")

    def strategy(panel: Panel) -> Signals:
        close = panel.close
        f, s = close.rolling(fast).mean(), close.rolling(slow).mean()
        return Signals(entry=_crossed_above(f, s), exit=_crossed_above(s, f),
                       score=close.pct_change(momentum, fill_method=None))
    return strategy


def donchian(entry_n: int = 55, exit_n: int = 20, momentum: int = 60):
    """Turtle-style breakout: close above the prior ``entry_n``-day high; exit
    below the prior ``exit_n``-day low."""
    if entry_n <= 0 or exit_n <= 0:
        raise ValueError("windows must be positive")

    def strategy(panel: Panel) -> Signals:
        prior_high = panel.high.rolling(entry_n).max().shift(1)
        prior_low = panel.low.rolling(exit_n).min().shift(1)
        return Signals(entry=panel.close > prior_high, exit=panel.close < prior_low,
                       score=panel.close.pct_change(momentum, fill_method=None))
    return strategy


def rsi(close: pd.DataFrame, n: int) -> pd.DataFrame:
    """Wilder's RSI."""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = gain / loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0).where(gain.notna())


def rsi_reversion(rsi_n: int = 2, entry_below: float = 10, trend_n: int = 200, exit_n: int = 5):
    """Buy a short-term oversold dip inside a long-term uptrend; exit on the
    first close back above a short moving average (Connors-style)."""

    def strategy(panel: Panel) -> Signals:
        close = panel.close
        r = rsi(close, rsi_n)
        entry = (close > close.rolling(trend_n).mean()) & (r < entry_below)
        return Signals(entry=entry, exit=close > close.rolling(exit_n).mean(), score=-r)
    return strategy


def momentum_rotation(lookback: int = 120, top_k: int = 5, keep_k: int | None = None,
                      trend_n: int = 200):
    """Month-end rotation into the ``top_k`` symbols by ``lookback``-day return
    (only those above their ``trend_n``-day average); a holding is sold at a
    month end once it drops out of the top ``keep_k`` (default 2 x top_k)."""
    keep = keep_k or 2 * top_k

    def strategy(panel: Panel) -> Signals:
        close = panel.close
        mom = close.pct_change(lookback, fill_method=None)
        eligible = mom.where(close > close.rolling(trend_n).mean())
        rank = eligible.rank(axis=1, ascending=False)
        index = close.index
        month_end = pd.Series(index.to_period("M"), index=index)
        is_rebalance = (month_end != month_end.shift(-1)).to_numpy()
        rebalance = pd.DataFrame(np.repeat(is_rebalance[:, None], close.shape[1], axis=1),
                                 index=index, columns=close.columns)
        entry = rebalance & (rank <= top_k)
        exit_ = rebalance & ~(rank <= keep)
        return Signals(entry=entry, exit=exit_, score=mom)
    return strategy


STRATEGIES = {
    "trend": trend_ma,
    "donchian": donchian,
    "rsi2": rsi_reversion,
    "momentum": momentum_rotation,
}
