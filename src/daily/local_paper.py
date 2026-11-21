"""Local forward test ("자체 모의매매") for the daily swing strategy.

No broker account involved: the ledger lives in ``data/daily/local/``.  Each
run after the close (16:30):

1. **settle** the pending plan on the first trading day after its signal
   date, at that day's official open -- exactly what the backtest assumes --
   but honouring the plan's limit prices (a buy fills only if the open is at
   or below its limit, a sell only if at or above), like the real orders
   would.  Sells settle before buys; costs follow ``CostModel``.
2. **plan** the next open from the updated ledger with the same
   ``decide_orders`` the backtest uses (via ``build_plan``).

It cannot measure real fill slippage (fills are assumed at the open); that
is what a broker run is for.  It does verify, day by day on unseen data,
that the operational loop and the strategy behave as backtested.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest import CostModel
from src.daily.backtest import Panel
from src.daily.paper import AccountSnapshot, Plan

TRADE_FIELDS = ("signal_date", "trade_date", "symbol", "side", "quantity", "limit_price",
                "ref_close", "open_price", "status", "fill_price", "cost", "realized_pnl", "reason")
EQUITY_FIELDS = ("date", "cash", "holdings_value", "equity", "positions")


@dataclass
class Ledger:
    cash: float
    # symbol -> [quantity, average price incl. buy fees, entry date ISO]
    holdings: dict[str, list] = field(default_factory=dict)
    pending_plan: str | None = None       # file name of the plan awaiting settlement

    @classmethod
    def load(cls, path: Path, initial_cash: float) -> "Ledger":
        if not path.exists():
            return cls(cash=initial_cash)
        return cls(**json.loads(path.read_text(encoding="utf-8")))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")

    def snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(cash=self.cash,
                               holdings={s: (int(q), float(p)) for s, (q, p, _) in self.holdings.items()})

    def entry_dates(self) -> dict[str, date]:
        return {s: date.fromisoformat(d) for s, (_, _, d) in self.holdings.items()}


def _append_csv(path: Path, fields: tuple[str, ...], rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        if new:
            writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})


def settle_day(plan: Plan, panel: Panel) -> pd.Timestamp | None:
    """The trading day the plan executes on: first bar after its signal date."""
    later = panel.close.index[panel.close.index > pd.Timestamp(plan.signal_date)]
    return later[0] if len(later) else None


def settle(ledger: Ledger, plan: Plan, panel: Panel, costs: CostModel) -> tuple[pd.Timestamp | None, list[dict]]:
    """Apply ``plan`` at the open of its execution day; returns (day, trade rows).
    Returns (None, []) when that day's bars are not available yet."""
    day = settle_day(plan, panel)
    if day is None:
        return None, []
    rows = []
    for order in sorted(plan.orders, key=lambda o: o.side != "sell"):
        open_price = panel.open.at[day, order.symbol] if order.symbol in panel.open.columns else np.nan
        volume = panel.volume.at[day, order.symbol] if order.symbol in panel.volume.columns else 0
        row = {"signal_date": plan.signal_date, "trade_date": day.date().isoformat(),
               "symbol": order.symbol, "side": order.side, "limit_price": order.limit_price,
               "ref_close": order.ref_close, "reason": order.reason,
               "open_price": "" if not np.isfinite(open_price) else open_price}
        tradable = bool(np.isfinite(open_price) and open_price > 0 and volume > 0)
        if order.side == "sell":
            held = ledger.holdings.get(order.symbol)
            quantity = min(order.quantity, int(held[0])) if held else 0
            row["quantity"] = quantity
            if not tradable or quantity <= 0:
                row["status"] = "not_tradable" if quantity > 0 else "not_held"
            elif open_price < order.limit_price:
                row["status"] = "unfilled_limit"
            else:
                value = open_price * quantity
                cost = costs.costs(0, value)
                avg = float(held[1])
                ledger.cash += value - cost
                row.update(status="filled", fill_price=open_price, cost=round(cost),
                           realized_pnl=round(value - cost - avg * quantity))
                if quantity >= int(held[0]):
                    del ledger.holdings[order.symbol]
                else:
                    held[0] = int(held[0]) - quantity
        else:
            row["quantity"] = order.quantity
            if not tradable:
                row["status"] = "not_tradable"
            elif open_price > order.limit_price:
                row["status"] = "unfilled_limit"
            else:
                affordable = math.floor(ledger.cash / (open_price * (1 + costs.commission_rate)))
                quantity = min(order.quantity, affordable)
                if quantity <= 0:
                    row["status"] = "no_cash"
                else:
                    value = open_price * quantity
                    cost = costs.costs(value, 0)
                    ledger.cash -= value + cost
                    ledger.holdings[order.symbol] = [quantity, (value + cost) / quantity,
                                                     day.date().isoformat()]
                    row.update(quantity=quantity, status="filled", fill_price=open_price,
                               cost=round(cost))
        rows.append(row)
    return day, rows


def mark_to_market(ledger: Ledger, panel: Panel) -> dict:
    last = panel.close.ffill().iloc[-1]
    value = sum(int(q) * float(last.get(s, p)) for s, (q, p, _) in ledger.holdings.items())
    return {"date": panel.close.index[-1].date().isoformat(), "cash": round(ledger.cash),
            "holdings_value": round(value), "equity": round(ledger.cash + value),
            "positions": " ".join(f"{s}x{int(q)}" for s, (q, _, _) in ledger.holdings.items())}


def record_equity(path: Path, row: dict) -> None:
    """Append, replacing a row already written for the same date (re-runs)."""
    rows = []
    if path.exists():
        with open(path, encoding="utf-8", newline="") as handle:
            rows = [r for r in csv.DictReader(handle) if r["date"] != row["date"]]
    rows.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=EQUITY_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


append_trades = lambda path, rows: _append_csv(path, TRADE_FIELDS, rows)  # noqa: E731
