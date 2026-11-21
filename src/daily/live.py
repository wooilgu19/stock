"""Small real-money run ("소액 실전") for the daily swing strategy.

Safety model -- every layer must agree before a real order is sent:

1. **Off by default.** ``DAILY_LIVE_ENABLED=true`` in .env arms it; a file
   named ``STOP`` in the live directory disarms it immediately (kill switch).
   This is separate from ``PAPER_TRADING``/``KIS_ENV``, which keep the
   intraday tick pipeline in paper mode.
2. **Strategy-owned positions only.** The account may hold the user's own
   shares.  The strategy only ever sees, sizes against and sells what its
   own filled orders bought (from its journal), capped by what the account
   really holds -- it can never sell a share it did not buy.
3. **Hard capital cap.** Strategy equity starts at ``capital`` and moves only
   with its own realized and unrealized P&L; cash for buys is the smaller of
   that budget and the account's orderable cash.
4. **Loss stop.** Once strategy equity falls ``max_loss`` below ``capital``,
   new buys are dropped (exits still go out).
5. **Per-order and per-day caps** (``max_order_value``, ``max_orders_per_day``)
   are checked again at send time.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest import CostModel
from src.daily.paper import AccountSnapshot, Plan


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    return float(value) if value else default


@dataclass(frozen=True)
class LiveLimits:
    enabled: bool = False
    capital: float = 1_500_000
    positions: int = 3
    max_loss: float = 300_000
    max_order_value: float = 800_000
    max_orders_per_day: int = 6

    @classmethod
    def from_env(cls) -> "LiveLimits":
        return cls(
            enabled=os.getenv("DAILY_LIVE_ENABLED", "").strip().lower() in {"1", "true", "yes"},
            capital=_env_float("DAILY_LIVE_CAPITAL", cls.capital),
            positions=int(_env_float("DAILY_LIVE_POSITIONS", cls.positions)),
            max_loss=_env_float("DAILY_LIVE_MAX_LOSS", cls.max_loss),
            max_order_value=_env_float("DAILY_LIVE_MAX_ORDER", cls.max_order_value),
            max_orders_per_day=int(_env_float("DAILY_LIVE_MAX_ORDERS", cls.max_orders_per_day)),
        )

    def __post_init__(self) -> None:
        if self.capital <= 0 or self.positions <= 0 or self.max_loss <= 0:
            raise ValueError("capital, positions and max_loss must be positive")
        if self.max_order_value <= 0 or self.max_orders_per_day <= 0:
            raise ValueError("order caps must be positive")


@dataclass(frozen=True)
class StrategyBook:
    holdings: dict[str, tuple[int, float, date]]   # symbol -> (qty, avg cost, entry date)
    realized_pnl: float


def strategy_book(journal: list[dict], costs: CostModel | None = None) -> StrategyBook:
    """Replay the strategy's own fills (in journal order) into positions.
    Buy cost basis includes fees; sell proceeds are net of fees and tax."""
    costs = costs or CostModel()
    holdings: dict[str, list] = {}
    realized = 0.0
    for row in journal:
        try:
            qty = int(float(row.get("filled_quantity") or 0))
            price = float(row.get("fill_price") or 0)
        except ValueError:
            continue
        if qty <= 0 or price <= 0:
            continue
        symbol = row["symbol"]
        if row["side"] == "buy":
            price *= 1 + costs.commission_rate
            held = holdings.get(symbol)
            if held:
                total = held[0] + qty
                held[1] = (held[0] * held[1] + qty * price) / total
                held[0] = total
            else:
                holdings[symbol] = [qty, price, date.fromisoformat(row["trade_date"])]
        else:
            held = holdings.get(symbol)
            if not held:
                continue
            price *= 1 - costs.commission_rate - costs.sell_tax_rate
            sold = min(qty, held[0])
            realized += (price - held[1]) * sold
            held[0] -= sold
            if held[0] <= 0:
                del holdings[symbol]
    return StrategyBook({s: (q, p, d) for s, (q, p, d) in holdings.items()}, realized)


def strategy_account(account: AccountSnapshot, book: StrategyBook, last_close: pd.Series,
                     limits: LiveLimits) -> tuple[AccountSnapshot, float]:
    """The slice of the real account the strategy may use: (snapshot, equity)."""
    holdings = {}
    for symbol, (qty, avg, _) in book.holdings.items():
        in_account = account.holdings.get(symbol, (0, 0.0))[0]
        if min(qty, in_account) > 0:
            holdings[symbol] = (min(qty, in_account), avg)
    value = sum(q * float(last_close.get(s, avg)) for s, (q, avg) in holdings.items()
                if np.isfinite(float(last_close.get(s, avg))))
    cost = sum(q * avg for q, avg in holdings.values())
    equity = limits.capital + book.realized_pnl + (value - cost)
    cash = max(0.0, min(equity - value, account.cash))
    return AccountSnapshot(cash=cash, holdings=holdings), equity


def apply_loss_stop(plan: Plan, equity: float, limits: LiveLimits) -> bool:
    """Drop buys once equity is ``max_loss`` under capital; True if it fired."""
    if equity > limits.capital - limits.max_loss:
        return False
    plan.orders = [o for o in plan.orders if o.side == "sell"]
    return True


def send_blockers(limits: LiveLimits, live_dir: Path) -> list[str]:
    reasons = []
    if not limits.enabled:
        reasons.append("DAILY_LIVE_ENABLED is not true")
    if (live_dir / "STOP").exists():
        reasons.append(f"kill switch file present: {live_dir / 'STOP'}")
    return reasons


def order_blocker(order, limits: LiveLimits, sent_today: int,
                  account: AccountSnapshot, book: StrategyBook) -> str | None:
    if sent_today >= limits.max_orders_per_day:
        return f"daily order cap {limits.max_orders_per_day} reached"
    if order.side == "buy" and order.quantity * order.limit_price > limits.max_order_value:
        return f"order value over DAILY_LIVE_MAX_ORDER {limits.max_order_value:,.0f}"
    if order.side == "sell":
        owned = book.holdings.get(order.symbol, (0, 0, None))[0]
        held = account.holdings.get(order.symbol, (0, 0))[0]
        if order.quantity > min(owned, held):
            return "sell exceeds shares the strategy bought"
    return None
