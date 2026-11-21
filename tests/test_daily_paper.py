import csv
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from src.backtest import CostModel
from src.daily.backtest import DailyConfig, Panel, Signals
from src.daily.data import DailyBar, write_bars
from src.daily.paper import (
    AccountSnapshot, Plan, apply_fills, build_plan, entry_dates_from_journal, fetch_account,
    limit_for, read_journal, slippage_pct, write_journal,
)
from src.models import OrderStatusUpdate

NO_COSTS = CostModel(commission_rate=0, sell_tax_rate=0)


def panel_of(closes: dict) -> Panel:
    index = pd.bdate_range("2026-11-02", periods=len(next(iter(closes.values()))))
    c = pd.DataFrame(closes, index=index, dtype=float)
    return Panel(open=c, high=c, low=c, close=c, volume=c * 0 + 100)


def strategy_with(entries=(), exits=(), score=None):
    def strategy(panel):
        entry = pd.DataFrame(False, index=panel.close.index, columns=panel.close.columns)
        exit_ = entry.copy()
        for s in entries:
            entry.iloc[-1, entry.columns.get_loc(s)] = True
        for s in exits:
            exit_.iloc[-1, exit_.columns.get_loc(s)] = True
        sc = pd.DataFrame({s: float((score or {}).get(s, 0)) for s in panel.close.columns},
                          index=panel.close.index)
        return Signals(entry, exit_, sc)
    return strategy


@pytest.mark.parametrize("side,ref,band,expected", [
    ("buy", 601_000, 0.05, 631_000),    # 631,050 -> down to 1,000 tick
    ("sell", 601_000, 0.05, 571_000),   # 570,950 -> up to 1,000 tick
    ("buy", 10_000, 0.05, 10_500),
    ("sell", 9_990, 0.05, 9_500),       # 9,490.5 -> up to 10 tick = 9,500 (tick 10 below 20k)
])
def test_limit_prices_round_to_krx_ticks(side, ref, band, expected):
    assert limit_for(side, ref, band) == expected


def test_limit_band_validation():
    with pytest.raises(ValueError):
        limit_for("buy", 100, 0.3)


def test_plan_sells_exits_and_sizes_buys_from_capped_equity():
    panel = panel_of({"000010": [100, 100, 100], "000020": [1_000, 1_000, 1_000],
                      "000030": [50_000, 50_000, 50_000]})
    account = AccountSnapshot(cash=1_000_000_000, holdings={"000010": (10, 90.0)})
    plan = build_plan(panel, strategy_with(entries=["000020", "000030"], exits=["000010"],
                                           score={"000020": 2, "000030": 1}),
                      account, DailyConfig(max_positions=5, costs=NO_COSTS), capital=10_000_000,
                      now=datetime(2026, 11, 4, 16, 30))
    assert plan.signal_date == "2026-11-04"
    assert plan.sizing_equity == 10_000_000                 # capped
    [sell, buy1, buy2] = plan.orders
    assert (sell.side, sell.symbol, sell.quantity, sell.reason) == ("sell", "000010", 10, "signal")
    assert (buy1.symbol, buy1.quantity) == ("000020", 2_000)   # 2M budget / 1,000
    assert (buy2.symbol, buy2.quantity) == ("000030", 40)
    assert buy1.limit_price == 1_050 and sell.limit_price == 95


def test_plan_respects_free_slots_and_cash():
    panel = panel_of({"000010": [100] * 2, "000020": [100] * 2, "000030": [100] * 2})
    # one slot left (max 2, one held); budget = (5,250 + 10,000) / 2 = 76 shares,
    # but cash only covers 50 shares at the 105 limit
    account = AccountSnapshot(cash=5_250, holdings={"000010": (100, 100.0)})
    plan = build_plan(panel, strategy_with(entries=["000020", "000030"], score={"000020": 1}),
                      account, DailyConfig(max_positions=2, costs=NO_COSTS), capital=None)
    [buy] = plan.orders
    assert buy.symbol == "000020"
    assert buy.quantity == 50          # floor(5,250 / 105)


def test_plan_json_round_trip():
    panel = panel_of({"000010": [100, 100]})
    plan = build_plan(panel, strategy_with(entries=["000010"]), AccountSnapshot(1_000_000, {}),
                      DailyConfig(costs=NO_COSTS))
    assert Plan.from_json(plan.to_json()) == plan


def test_journal_fills_and_slippage(tmp_path):
    rows = [{"signal_date": "2026-11-10", "trade_date": "2026-11-11", "symbol": "000810",
             "side": "buy", "quantity": 3, "order_id": "123", "status": "submitted"},
            {"signal_date": "2026-11-10", "trade_date": "2026-11-11", "symbol": "000020",
             "side": "sell", "quantity": 5, "order_id": "124", "status": "submitted"}]
    updates = [OrderStatusUpdate("123", "filled", 3, 602_000.0),
               OrderStatusUpdate("124", "filled", 5, 990.0)]
    opens = {"000810": 600_000.0, "000020": 1_000.0}
    assert apply_fills(rows, updates, lambda s, d: opens[s]) == 2
    assert rows[0]["slippage_pct"] == pytest.approx(0.3333, abs=1e-4)   # paid above open
    assert rows[1]["slippage_pct"] == pytest.approx(1.0)               # sold below open
    path = tmp_path / "journal.csv"
    write_journal(path, rows)
    back = read_journal(path)
    assert back[0]["status"] == "filled" and back[0]["fill_price"] == "602000.0"
    assert entry_dates_from_journal(back) == {"000810": date(2026, 11, 11)}


def test_slippage_sign():
    assert slippage_pct("buy", 101, 100) == pytest.approx(1)
    assert slippage_pct("sell", 101, 100) == pytest.approx(-1)


def test_fetch_account_parses_balance():
    class Client:
        app_key = app_secret = "x"

        def access_token(self):
            return "t"

        def _request(self, method, path, **kwargs):
            assert kwargs["headers"]["tr_id"] == "VTTC8434R"
            return {"output1": [{"pdno": "000810", "hldg_qty": "3", "pchs_avg_pric": "602000.0"},
                                {"pdno": "000020", "hldg_qty": "0", "pchs_avg_pric": "0"}],
                    "output2": [{"dnca_tot_amt": "8000000", "prvs_rcdl_excc_amt": "8194000"}]}
    account = fetch_account(Client(), "12345678")
    assert account.holdings == {"000810": (3, 602_000.0)}
    assert account.cash == 8_194_000


def test_cli_plan_dry_run_offline(tmp_path, capsys):
    from scripts.daily_paper import main

    daily = tmp_path / "daily"
    rng = np.random.default_rng(1)
    for symbol in ("000010", "000020"):
        prices = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.02, 260)))
        days = pd.bdate_range("2025-11-03", periods=260)
        write_bars(daily / f"{symbol}.csv",
                   [DailyBar(d.date(), p, p, p, p, 100, 1) for d, p in zip(days, prices)])
    history = tmp_path / "history.csv"
    with open(history, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["as_of", "market", "rank", "symbol", "name", "market_cap"])
        writer.writerows([["2026-01-02", "KOSPI", 1, "000010", "a", 2],
                          ["2026-01-02", "KOSPI", 2, "000020", "b", 1]])
    paper = tmp_path / "paper"
    assert main(["plan", "--dry-run", "--no-refresh", "--dir", str(daily), "--history",
                 str(history), "--paper-dir", str(paper)]) == 0
    assert "signal date" in capsys.readouterr().out
    assert len(list(paper.glob("plan_*_dry.json"))) == 1


def test_cli_execute_needs_paper_credentials_in_kis_mode(tmp_path, capsys):
    from scripts.daily_paper import main

    with pytest.raises(SystemExit, match="모의투자"):
        main(["execute", "--mode", "kis", "--paper-dir", str(tmp_path)])
    # auto falls back to the local ledger, where there is nothing to send
    assert main(["execute", "--paper-dir", str(tmp_path)]) == 0
    assert "local mode" in capsys.readouterr().out


# ---------- local forward test (자체 모의매매) ----------

from src.daily.local_paper import Ledger, mark_to_market, record_equity, settle  # noqa: E402
from src.daily.paper import PlannedOrder  # noqa: E402


def bar_panel(rows: dict) -> Panel:
    """rows: symbol -> list of (open, close) per business day from 2026-11-02 (Mon)."""
    index = pd.bdate_range("2026-11-02", periods=len(next(iter(rows.values()))))
    o = pd.DataFrame({s: [r[0] for r in v] for s, v in rows.items()}, index=index, dtype=float)
    c = pd.DataFrame({s: [r[1] for r in v] for s, v in rows.items()}, index=index, dtype=float)
    return Panel(open=o, high=pd.concat([o, c]).groupby(level=0).max(),
                 low=pd.concat([o, c]).groupby(level=0).min(), close=c, volume=c * 0 + 100)


def plan_of(signal_date, orders):
    return Plan(signal_date=signal_date, created_at="", sizing_equity=0, cash=0, holdings={},
                orders=[PlannedOrder(*o) for o in orders])


def test_settle_fills_at_next_open_within_limits():
    panel = bar_panel({"000010": [(100, 100), (102, 104)], "000020": [(50, 50), (56, 55)]})
    ledger = Ledger(cash=10_000)
    plan = plan_of("2026-11-02", [("000010", "buy", 50, 105, 100.0, "entry"),
                                  ("000020", "buy", 10, 52, 50.0, "entry")])   # opens 56 > 52
    day, rows = settle(ledger, plan, panel, CostModel(commission_rate=0.001, sell_tax_rate=0.002))
    assert day == pd.Timestamp("2026-11-03")
    assert [r["status"] for r in rows] == ["filled", "unfilled_limit"]
    assert ledger.holdings["000010"][0] == 50
    assert ledger.holdings["000010"][2] == "2026-11-03"
    assert ledger.cash == pytest.approx(10_000 - 50 * 102 * 1.001)


def test_settle_sell_realizes_pnl_and_respects_limit():
    panel = bar_panel({"000010": [(100, 100), (110, 111)]})
    ledger = Ledger(cash=0, holdings={"000010": [10, 100.0, "2026-10-30"]})
    plan = plan_of("2026-11-02", [("000010", "sell", 10, 95, 100.0, "signal")])
    _, [row] = settle(ledger, plan, panel, NO_COSTS)
    assert row["status"] == "filled" and row["realized_pnl"] == 100
    assert ledger.holdings == {} and ledger.cash == 1_100

    gap_down = bar_panel({"000010": [(100, 100), (90, 91)]})
    ledger = Ledger(cash=0, holdings={"000010": [10, 100.0, "2026-10-30"]})
    _, [row] = settle(ledger, plan, gap_down, NO_COSTS)
    assert row["status"] == "unfilled_limit" and "000010" in ledger.holdings


def test_settle_waits_for_next_trading_day_and_buys_are_cash_limited():
    panel = bar_panel({"000010": [(100, 100)]})
    plan = plan_of("2026-11-02", [("000010", "buy", 10, 105, 100.0, "entry")])
    assert settle(Ledger(cash=1_000), plan, panel, NO_COSTS) == (None, [])

    panel = bar_panel({"000010": [(100, 100), (104, 104)]})
    ledger = Ledger(cash=500)
    _, [row] = settle(ledger, plan, panel, NO_COSTS)
    assert row["quantity"] == 4 and ledger.cash == pytest.approx(84)


def test_ledger_round_trip_and_equity_rows(tmp_path):
    ledger = Ledger(cash=1_000, holdings={"000010": [2, 100.0, "2026-11-03"]}, pending_plan="p.json")
    ledger.save(tmp_path / "ledger.json")
    assert Ledger.load(tmp_path / "ledger.json", 0) == ledger
    assert Ledger.load(tmp_path / "missing.json", 5).cash == 5
    panel = bar_panel({"000010": [(100, 120)]})
    row = mark_to_market(ledger, panel)
    assert row["equity"] == 1_240 and row["positions"] == "000010x2"
    record_equity(tmp_path / "eq.csv", row)
    record_equity(tmp_path / "eq.csv", {**row, "equity": 1_250})   # same date replaces
    assert read_journal(tmp_path / "eq.csv")[0]["equity"] == "1250"


def test_cli_local_plan_then_settle(tmp_path, capsys):
    """Two plan runs a day apart: the second settles the first at the open."""
    from scripts.daily_paper import main

    daily, history = tmp_path / "daily", tmp_path / "history.csv"
    days = pd.bdate_range("2025-11-03", periods=261)
    # steady uptrend (above its 200-day average) with a two-day dip at the end -> RSI(2) < 10
    prices = list(np.linspace(100, 200, 258)) + [190, 180, 181]
    write_bars(daily / "000010.csv",
               [DailyBar(d.date(), p, p, p, p, 100, 1) for d, p in zip(days[:-1], prices[:-1])])
    with open(history, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["as_of", "market", "rank", "symbol", "name", "market_cap"])
        writer.writerow(["2026-01-02", "KOSPI", 1, "000010", "a", 1])
    local = tmp_path / "local"
    common = ["--mode", "local", "--no-refresh", "--dir", str(daily), "--history", str(history),
              "--local-dir", str(local)]
    assert main(["plan", *common]) == 0
    first = capsys.readouterr().out
    assert "buy  000010" in first

    # the next day's bar arrives: open 181 is inside the buy limit
    write_bars(daily / "000010.csv",
               [DailyBar(d.date(), p, p, p, p, 100, 1) for d, p in zip(days, prices)])
    assert main(["plan", *common]) == 0
    second = capsys.readouterr().out
    assert "settled" in second and "filled" in second
    ledger = Ledger.load(local / "ledger.json", 0)
    assert "000010" in ledger.holdings
    assert main(["report", "--mode", "local", "--local-dir", str(local)]) == 0
    assert "자체 모의매매" in capsys.readouterr().out
