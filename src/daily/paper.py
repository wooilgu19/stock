"""Daily swing paper trading on the KIS 모의투자 server.

Flow (one trading day apart):

1. **plan** (after the close, e.g. 16:30): refresh daily bars, read the
   paper account, and run the *same* close-of-day decision as the backtest
   (``decide_orders``) to write tomorrow's orders to a plan file.
2. **execute** (next morning, 08:40-09:00 opening auction): submit the
   plan's sells, then buys, as limit orders priced ``band`` away from the
   reference close, so they fill at the auction's open price unless the
   open gaps further than ``band`` (then the order simply does not fill).
3. **reconcile** (next plan run): read fills back from KIS and record each
   fill's slippage against that day's official open -- the price the
   backtest assumes.  Slippage is the main risk measured in backtests.

Everything is journaled under ``data/daily/paper/`` (gitignored).
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from src.backtest import krx_tick_size
from src.daily.backtest import DailyConfig, HeldPosition, Panel, Strategy, apply_universe, decide_orders

JOURNAL_FIELDS = (
    "signal_date", "trade_date", "symbol", "side", "quantity", "limit_price", "ref_close",
    "reason", "order_id", "status", "filled_quantity", "fill_price", "open_price",
    "slippage_pct", "error",
)


# ---------- account ----------

@dataclass(frozen=True)
class AccountSnapshot:
    cash: float                                   # orderable cash (D+2 settled)
    holdings: dict[str, tuple[int, float]]        # symbol -> (quantity, average price)


class RestClient(Protocol):
    app_key: str
    app_secret: str

    def access_token(self) -> str: ...
    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]: ...


def fetch_account(client: RestClient, account_number: str, product_code: str = "01",
                  paper_trading: bool = True) -> AccountSnapshot:
    """KIS 주식잔고조회 (VTTC8434R on 모의투자)."""
    body = client._request(
        "GET", "/uapi/domestic-stock/v1/trading/inquire-balance",
        headers={"authorization": f"Bearer {client.access_token()}",
                 "appkey": client.app_key, "appsecret": client.app_secret,
                 "tr_id": "VTTC8434R" if paper_trading else "TTTC8434R"},
        params={"CANO": account_number, "ACNT_PRDT_CD": product_code, "AFHR_FLPR_YN": "N",
                "OFL_YN": "", "INQR_DVSN": "02", "UNPR_DVSN": "01", "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
                "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""},
    )
    holdings = {}
    for row in body.get("output1") or []:
        quantity = int(float(row.get("hldg_qty", "0") or 0))
        if quantity > 0:
            holdings[str(row["pdno"])] = (quantity, float(row.get("pchs_avg_pric", "0") or 0))
    summary = (body.get("output2") or [{}])[0]
    cash = float(summary.get("prvs_rcdl_excc_amt") or summary.get("dnca_tot_amt") or 0)
    return AccountSnapshot(cash=cash, holdings=holdings)


# ---------- prices ----------

def round_to_tick(price: float, up: bool) -> int:
    tick = krx_tick_size(price)
    steps = price / tick
    return int((math.ceil(steps) if up else math.floor(steps)) * tick)


def limit_for(side: str, ref_close: float, band: float) -> int:
    """Buy: at most ref*(1+band) (rounded down); sell: at least ref*(1-band)
    (rounded up) -- always inside KRX's +-30% daily limit for band < 0.3."""
    if not 0 < band < 0.3:
        raise ValueError("band must be between 0 and 0.3")
    if side == "buy":
        return round_to_tick(ref_close * (1 + band), up=False)
    return round_to_tick(ref_close * (1 - band), up=True)


# ---------- plan ----------

@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: str            # "buy" | "sell"
    quantity: int
    limit_price: int
    ref_close: float
    reason: str


@dataclass
class Plan:
    signal_date: str
    created_at: str
    sizing_equity: float
    cash: float
    holdings: dict[str, list]
    orders: list[PlannedOrder] = field(default_factory=list)

    def to_json(self) -> str:
        data = asdict(self)
        return json.dumps(data, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Plan":
        data = json.loads(text)
        data["orders"] = [PlannedOrder(**o) for o in data["orders"]]
        return cls(**data)


def build_plan(panel: Panel, strategy: Strategy, account: AccountSnapshot, cfg: DailyConfig,
               eligible: pd.DataFrame | None = None, capital: float | None = None,
               band: float = 0.05, entry_dates: dict[str, date] | None = None,
               now: datetime | None = None) -> Plan:
    """Tomorrow's orders from the latest close in ``panel``.

    Sizing mirrors the backtest: each new position gets equity / max_positions,
    where equity is the account value at the close, capped at ``capital`` so a
    large paper account trades like the backtested 10M.  Buys may also use
    today's planned sell proceeds (KRX lets sale proceeds fund same-day buys).
    """
    day = panel.close.index[-1]
    signals = apply_universe(strategy(panel), eligible, panel)
    closes = panel.close
    entry_dates = entry_dates or {}

    held: dict[str, HeldPosition] = {}
    for symbol, (_qty, avg_price) in account.holdings.items():
        start = entry_dates.get(symbol)
        bars = int((closes.index >= pd.Timestamp(start)).sum()) if start else 0
        held[symbol] = HeldPosition(avg_price, bars)

    exits, entries = decide_orders(day, signals, closes, held, cfg)
    last_close = closes.ffill().iloc[-1]

    def ref(symbol: str) -> float:
        value = last_close.get(symbol, np.nan)
        if not np.isfinite(value):
            raise ValueError(f"no recent close for {symbol}")
        return float(value)

    orders: list[PlannedOrder] = []
    proceeds = 0.0
    for symbol, reason in exits.items():
        quantity, _ = account.holdings[symbol]
        price = ref(symbol)
        orders.append(PlannedOrder(symbol, "sell", quantity, limit_for("sell", price, band),
                                   price, reason))
        proceeds += quantity * price * (1 - cfg.costs.commission_rate - cfg.costs.sell_tax_rate)

    holdings_value = sum(q * ref(s) for s, (q, _) in account.holdings.items())
    equity = account.cash + holdings_value
    sizing_equity = min(equity, capital) if capital else equity
    budget = sizing_equity / cfg.max_positions
    available = account.cash + proceeds
    for symbol in entries:
        price = ref(symbol)
        limit = limit_for("buy", price, band)
        quantity = math.floor(budget / price)
        # the order is reserved at its limit price, so cash must cover that
        quantity = min(quantity, math.floor(available / (limit * (1 + cfg.costs.commission_rate))))
        if quantity <= 0:
            continue
        available -= quantity * limit * (1 + cfg.costs.commission_rate)
        orders.append(PlannedOrder(symbol, "buy", quantity, limit, price, "entry"))

    return Plan(
        signal_date=day.date().isoformat(),
        created_at=(now or datetime.now()).isoformat(timespec="seconds"),
        sizing_equity=round(sizing_equity), cash=round(account.cash),
        holdings={s: [q, p] for s, (q, p) in account.holdings.items()},
        orders=orders,
    )


# ---------- journal ----------

def read_journal(path: str | Path) -> list[dict[str, str]]:
    path = Path(path)
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def write_journal(path: str | Path, rows: list[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=JOURNAL_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in JOURNAL_FIELDS})


def entry_dates_from_journal(rows: list[dict[str, str]]) -> dict[str, date]:
    """Latest filled buy date per symbol (for max-hold bookkeeping)."""
    out: dict[str, date] = {}
    for row in rows:
        if row["side"] == "buy" and row.get("status") == "filled" and row.get("trade_date"):
            out[row["symbol"]] = date.fromisoformat(row["trade_date"])
    return out


def slippage_pct(side: str, fill: float, open_price: float) -> float:
    """Positive = worse than the open the backtest assumes."""
    diff = (fill - open_price) if side == "buy" else (open_price - fill)
    return diff / open_price * 100


def apply_fills(rows: list[dict[str, Any]], updates: list[Any],
                open_lookup) -> int:
    """Update journal rows from KIS order-status updates; returns rows changed.
    ``open_lookup(symbol, trade_date) -> float | None`` gives the official open."""
    by_id = {u.broker_order_id: u for u in updates}
    changed = 0
    for row in rows:
        update = by_id.get(row.get("order_id") or "")
        if update is None:
            continue
        row["status"] = update.status
        row["filled_quantity"] = update.filled_quantity
        if update.average_fill_price:
            row["fill_price"] = update.average_fill_price
            open_price = open_lookup(row["symbol"], row["trade_date"])
            if open_price:
                row["open_price"] = open_price
                row["slippage_pct"] = round(
                    slippage_pct(row["side"], float(update.average_fill_price), open_price), 4)
        changed += 1
    return changed
