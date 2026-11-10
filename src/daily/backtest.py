"""Portfolio backtester for daily swing strategies.

Timing (no look-ahead): a strategy's signals for day *t* may use data up to
and including the close of *t*; the resulting orders execute at the open of
the next trading day *t+1*.  Exits are executed before entries, so cash
freed by a sale can fund a purchase the same morning.

Sizing: at most ``max_positions`` holdings; each new position gets
``equity / max_positions`` (capped by available cash), rounded down to
whole shares.  Costs follow ``src.backtest.CostModel`` (fees on both legs,
tax on sells).  A day with zero volume (trading halt) or no price is never
traded; a holding whose price history ends (delisting/merger) is closed at
its last close on the next trading day (reason ``delisted``).  Positions still open on the last day are valued at the close
(unrealized, not counted as trades).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest import CostModel
from src.daily.data import read_bars


@dataclass(frozen=True)
class Panel:
    """Wide OHLCV frames: index = trading dates, columns = symbols."""

    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame

    @property
    def symbols(self) -> list[str]:
        return list(self.close.columns)

    @classmethod
    def from_frames(cls, frames: dict[str, pd.DataFrame]) -> "Panel":
        def wide(column: str) -> pd.DataFrame:
            return pd.DataFrame({s: f[column] for s, f in frames.items()}).sort_index()
        return cls(*(wide(c) for c in ("open", "high", "low", "close", "volume")))


def load_panel(directory: str | Path, symbols: Iterable[str]) -> Panel:
    frames = {}
    for symbol in symbols:
        bars = read_bars(Path(directory) / f"{symbol}.csv")
        if not bars:
            continue
        frame = pd.DataFrame([b.__dict__ for b in bars])
        frame["date"] = pd.to_datetime(frame["date"])
        frames[symbol] = frame.set_index("date")
    if not frames:
        raise ValueError(f"no cached daily bars under {directory}")
    return Panel.from_frames(frames)


@dataclass(frozen=True)
class Signals:
    """Boolean entry/exit frames aligned with the panel, plus a ranking score
    (higher is preferred) used when entries exceed free slots."""

    entry: pd.DataFrame
    exit: pd.DataFrame
    score: pd.DataFrame


Strategy = Callable[[Panel], Signals]


@dataclass(frozen=True)
class DailyConfig:
    initial_cash: float = 10_000_000
    max_positions: int = 5
    stop_loss_pct: float | None = None   # e.g. 8 -> exit next open after close <= entry * 0.92
    max_hold_days: int | None = None
    costs: CostModel = field(default_factory=CostModel)

    def __post_init__(self) -> None:
        if self.initial_cash <= 0 or self.max_positions <= 0:
            raise ValueError("initial_cash and max_positions must be positive")
        if self.stop_loss_pct is not None and not 0 < self.stop_loss_pct < 100:
            raise ValueError("stop_loss_pct must be between 0 and 100")
        if self.max_hold_days is not None and self.max_hold_days <= 0:
            raise ValueError("max_hold_days must be positive")


@dataclass(frozen=True)
class Trade:
    symbol: str
    entry_date: date
    entry_price: float
    exit_date: date
    exit_price: float
    shares: int
    reason: str
    net_pnl: float

    @property
    def net_return(self) -> float:
        return self.net_pnl / (self.entry_price * self.shares)

    @property
    def hold_days(self) -> int:
        return (self.exit_date - self.entry_date).days


@dataclass
class _Holding:
    shares: int
    price: float
    entry_date: date
    entry_cost: float
    bars_held: int = 0


@dataclass(frozen=True)
class HeldPosition:
    """What the close-of-day decision needs to know about a holding."""

    entry_price: float
    bars_held: int


def apply_universe(signals: Signals, eligible: pd.DataFrame | None, panel: Panel) -> Signals:
    """Restrict *entries* to point-in-time members; exits are never blocked."""
    if eligible is None:
        return signals
    allowed = eligible.reindex(index=panel.close.index, columns=panel.close.columns,
                               fill_value=False).astype(bool)
    return Signals(signals.entry.fillna(False).astype(bool) & allowed, signals.exit, signals.score)


def decide_orders(day: pd.Timestamp, signals: Signals, closes: pd.DataFrame,
                  holdings: dict[str, HeldPosition], cfg: DailyConfig,
                  already_exiting: Iterable[str] = ()) -> tuple[dict[str, str], list[str]]:
    """Close-of-``day`` decision shared by the backtest and live paper trading:
    returns (new exits {symbol: reason}, entries ranked best first) to send
    at the next open.  Entries fill the slots left after those exits."""
    exiting = set(already_exiting)
    exits: dict[str, str] = {}
    for symbol, h in holdings.items():
        if symbol in exiting:
            continue
        close = closes.at[day, symbol] if symbol in closes.columns else np.nan
        exit_flag = symbol in signals.exit.columns and bool(signals.exit.at[day, symbol])
        if exit_flag:
            exits[symbol] = "signal"
        elif (cfg.stop_loss_pct is not None and np.isfinite(close)
              and close <= h.entry_price * (1 - cfg.stop_loss_pct / 100)):
            exits[symbol] = "stop"
        elif cfg.max_hold_days is not None and h.bars_held >= cfg.max_hold_days:
            exits[symbol] = "time"
    free = cfg.max_positions - len(holdings) + len(exiting | set(exits))
    if free <= 0:
        return exits, []
    row = signals.entry.loc[day]
    candidates = [s for s in row.index[row.fillna(False).astype(bool)]
                  if s not in holdings and np.isfinite(closes.at[day, s])]
    candidates.sort(key=lambda s: signals.score.at[day, s]
                    if np.isfinite(signals.score.at[day, s]) else -np.inf, reverse=True)
    return exits, candidates[:free]


@dataclass
class DailyResult:
    equity: pd.Series
    trades: list[Trade]
    exposure: pd.Series      # invested fraction of equity per day


def run_daily_backtest(panel: Panel, strategy: Strategy, config: DailyConfig | None = None,
                       start: str | date | None = None, end: str | date | None = None,
                       eligible: pd.DataFrame | None = None) -> DailyResult:
    """``eligible`` (same shape as the panel) restricts *new entries* to
    point-in-time universe members; exits are never blocked by it."""
    cfg = config or DailyConfig()
    # computed on full history so indicators are warm at `start`
    signals = apply_universe(strategy(panel), eligible, panel)
    dates = panel.close.index
    mask = np.ones(len(dates), dtype=bool)
    if start is not None:
        mask &= dates >= pd.Timestamp(start)
    if end is not None:
        mask &= dates <= pd.Timestamp(end)
    trade_dates = dates[mask]
    if len(trade_dates) == 0:
        raise ValueError("no trading days in the requested range")

    cash = cfg.initial_cash
    holdings: dict[str, _Holding] = {}
    pending_exit: dict[str, str] = {}
    pending_entry: list[str] = []
    trades: list[Trade] = []
    equity_values, exposure_values = [], []

    opens, closes, volumes = panel.open, panel.close, panel.volume
    # Last seen close per symbol: values a halted holding, and is the exit
    # price once a symbol's history ends (delisting, merger, holding-company
    # conversion) -- otherwise such a position could never be sold.
    last_close = closes.ffill()
    last_bar = {s: closes[s].last_valid_index() for s in closes.columns}

    def close_position(symbol: str, day: pd.Timestamp, price: float, reason: str) -> None:
        nonlocal cash
        h = holdings.pop(symbol)
        value = price * h.shares
        cost = cfg.costs.costs(0, value)
        cash += value - cost
        trades.append(Trade(symbol, h.entry_date, h.price, day.date(), price, h.shares,
                            reason, value - cost - h.price * h.shares - h.entry_cost))
        pending_exit.pop(symbol, None)

    def tradable(symbol: str, day: pd.Timestamp) -> bool:
        price, volume = opens.at[day, symbol], volumes.at[day, symbol]
        return bool(np.isfinite(price) and price > 0 and np.isfinite(volume) and volume > 0)

    for day in trade_dates:
        # 1) morning: exits, then entries, at today's open
        for symbol in [s for s in holdings if last_bar[s] is not None and day > last_bar[s]]:
            close_position(symbol, day, last_close.at[day, symbol], "delisted")
        for symbol, reason in list(pending_exit.items()):
            if symbol in holdings and tradable(symbol, day):
                close_position(symbol, day, cfg.costs.sell_fill(opens.at[day, symbol]), reason)
        if pending_entry:
            equity_now = cash + sum(h.shares * (opens.at[day, s] if np.isfinite(opens.at[day, s])
                                                else last_close.at[day, s])
                                    for s, h in holdings.items())
            budget = equity_now / cfg.max_positions
            for symbol in pending_entry:
                if len(holdings) >= cfg.max_positions:
                    break
                if symbol in holdings or not tradable(symbol, day):
                    continue
                price = cfg.costs.buy_fill(opens.at[day, symbol])
                per_share = price * (1 + cfg.costs.commission_rate)
                shares = math.floor(min(budget, cash) / per_share)
                if shares <= 0:
                    continue
                entry_cost = cfg.costs.costs(price * shares, 0)
                cash -= price * shares + entry_cost
                holdings[symbol] = _Holding(shares, price, day.date(), entry_cost)
            pending_entry = []

        # 2) close: mark to market
        invested = 0.0
        for symbol, h in holdings.items():
            close = last_close.at[day, symbol]
            invested += h.shares * (close if np.isfinite(close) else h.price)
            h.bars_held += 1
        equity = cash + invested
        equity_values.append(equity)
        exposure_values.append(invested / equity if equity > 0 else 0.0)

        # 3) close: decide tomorrow's orders
        held = {s: HeldPosition(h.price, h.bars_held) for s, h in holdings.items()}
        exits, pending_entry = decide_orders(day, signals, closes, held, cfg,
                                             already_exiting=pending_exit)
        pending_exit.update(exits)

    return DailyResult(pd.Series(equity_values, index=trade_dates),
                       trades, pd.Series(exposure_values, index=trade_dates))


@dataclass(frozen=True)
class Metrics:
    total_return: float
    cagr: float
    max_drawdown: float
    sharpe: float
    trades: int
    win_rate: float
    avg_trade_return: float
    avg_hold_days: float
    exposure: float


def metrics(result: DailyResult) -> Metrics:
    equity = result.equity
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    total = equity.iloc[-1] / equity.iloc[0] - 1
    returns = equity.pct_change().dropna()
    sharpe = float(returns.mean() / returns.std() * np.sqrt(252)) if returns.std() > 0 else 0.0
    drawdown = equity / equity.cummax() - 1
    trades = result.trades
    return Metrics(
        total_return=float(total),
        cagr=float((1 + total) ** (1 / years) - 1),
        max_drawdown=float(drawdown.min()),
        sharpe=sharpe,
        trades=len(trades),
        win_rate=float(np.mean([t.net_pnl > 0 for t in trades])) if trades else 0.0,
        avg_trade_return=float(np.mean([t.net_return for t in trades])) if trades else 0.0,
        avg_hold_days=float(np.mean([t.hold_days for t in trades])) if trades else 0.0,
        exposure=float(result.exposure.mean()),
    )


def equal_weight_benchmark(panel: Panel, start: str | date | None = None,
                           end: str | date | None = None,
                           eligible: pd.DataFrame | None = None) -> pd.Series:
    """Daily-rebalanced equal-weight index of every symbol with a price (no
    costs); with ``eligible``, only of the members as of the previous close."""
    returns = panel.close.pct_change(fill_method=None)
    if eligible is not None:
        members = eligible.reindex(index=returns.index, columns=returns.columns,
                                   fill_value=False).astype(bool).shift(1, fill_value=False)
        returns = returns.where(members)
    if start is not None:
        returns = returns[returns.index >= pd.Timestamp(start)]
    if end is not None:
        returns = returns[returns.index <= pd.Timestamp(end)]
    daily = returns.mean(axis=1, skipna=True).fillna(0.0)
    daily.iloc[0] = 0.0
    return (1 + daily).cumprod()


def series_metrics(equity: pd.Series) -> tuple[float, float, float]:
    """(CAGR, max drawdown, Sharpe) for an equity/index series."""
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    total = equity.iloc[-1] / equity.iloc[0] - 1
    returns = equity.pct_change().dropna()
    sharpe = float(returns.mean() / returns.std() * np.sqrt(252)) if returns.std() > 0 else 0.0
    return float((1 + total) ** (1 / years) - 1), float((equity / equity.cummax() - 1).min()), sharpe
