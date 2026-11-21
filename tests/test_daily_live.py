from datetime import date

import pandas as pd
import pytest

from src.backtest import CostModel
from src.daily.live import (
    LiveLimits, apply_loss_stop, order_blocker, send_blockers, strategy_account, strategy_book,
)
from src.daily.paper import AccountSnapshot, Plan, PlannedOrder

NO_COSTS = CostModel(commission_rate=0, sell_tax_rate=0)


def fill(side, symbol, qty, price, day="2026-11-24"):
    return {"side": side, "symbol": symbol, "filled_quantity": str(qty), "fill_price": str(price),
            "trade_date": day, "status": "filled"}


def test_book_replays_only_strategy_fills():
    journal = [fill("buy", "000810", 3, 600_000), fill("buy", "000810", 1, 640_000),
               {"side": "buy", "symbol": "005930", "filled_quantity": "", "fill_price": "",
                "trade_date": "2026-11-24", "status": "error"},
               fill("sell", "000810", 2, 650_000, "2026-11-26")]
    book = strategy_book(journal, NO_COSTS)
    assert book.holdings == {"000810": (2, 610_000.0, date(2026, 11, 24))}
    assert book.realized_pnl == pytest.approx(2 * 40_000)


def test_book_costs_reduce_realized_pnl():
    journal = [fill("buy", "A", 10, 100), fill("sell", "A", 10, 100)]
    book = strategy_book(journal, CostModel(commission_rate=0.001, sell_tax_rate=0.002))
    assert book.realized_pnl == pytest.approx(10 * (100 * 0.997 - 100 * 1.001))
    assert book.holdings == {}


def test_strategy_account_ignores_users_own_shares_and_caps_cash():
    # the user also holds 100 shares of 005930 and has 50M cash in the account
    account = AccountSnapshot(cash=50_000_000, holdings={"005930": (100, 50_000.0),
                                                        "000810": (2, 600_000.0)})
    book = strategy_book([fill("buy", "000810", 2, 600_000)], NO_COSTS)
    closes = pd.Series({"005930": 55_000.0, "000810": 650_000.0})
    snapshot, equity = strategy_account(account, book, closes, LiveLimits(capital=1_500_000))
    assert snapshot.holdings == {"000810": (2, 600_000.0)}           # 005930 is invisible
    assert equity == pytest.approx(1_500_000 + 2 * 50_000)
    assert snapshot.cash == pytest.approx(equity - 2 * 650_000)      # not the 50M


def test_strategy_account_never_claims_more_than_the_account_holds():
    account = AccountSnapshot(cash=0, holdings={"000810": (1, 600_000.0)})   # user sold one
    book = strategy_book([fill("buy", "000810", 2, 600_000)], NO_COSTS)
    snapshot, _ = strategy_account(account, book, pd.Series({"000810": 600_000.0}), LiveLimits())
    assert snapshot.holdings == {"000810": (1, 600_000.0)}


def test_loss_stop_drops_buys_only():
    plan = Plan("2026-11-24", "", 0, 0, {}, [PlannedOrder("A", "sell", 1, 90, 95.0, "signal"),
                                             PlannedOrder("B", "buy", 1, 105, 100.0, "entry")])
    limits = LiveLimits(capital=1_500_000, max_loss=300_000)
    assert not apply_loss_stop(plan, 1_300_000, limits) and len(plan.orders) == 2
    assert apply_loss_stop(plan, 1_200_000, limits)
    assert [o.side for o in plan.orders] == ["sell"]


def test_send_blockers_default_off_and_kill_switch(tmp_path):
    assert send_blockers(LiveLimits(), tmp_path) == ["DAILY_LIVE_ENABLED is not true"]
    assert send_blockers(LiveLimits(enabled=True), tmp_path) == []
    (tmp_path / "STOP").write_text("")
    assert "kill switch" in send_blockers(LiveLimits(enabled=True), tmp_path)[0]


def test_order_blockers():
    limits = LiveLimits(max_order_value=800_000, max_orders_per_day=2)
    account = AccountSnapshot(cash=0, holdings={"000810": (2, 600_000.0), "005930": (100, 1.0)})
    book = strategy_book([fill("buy", "000810", 2, 600_000)], NO_COSTS)
    buy_big = PlannedOrder("000660", "buy", 1, 1_400_000, 1_350_000.0, "entry")
    sell_users = PlannedOrder("005930", "sell", 100, 50_000, 52_000.0, "signal")
    sell_ok = PlannedOrder("000810", "sell", 2, 570_000, 600_000.0, "signal")
    assert "DAILY_LIVE_MAX_ORDER" in order_blocker(buy_big, limits, 0, account, book)
    assert "strategy bought" in order_blocker(sell_users, limits, 0, account, book)
    assert order_blocker(sell_ok, limits, 0, account, book) is None
    assert "daily order cap" in order_blocker(sell_ok, limits, 2, account, book)


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("DAILY_LIVE_ENABLED", "true")
    monkeypatch.setenv("DAILY_LIVE_CAPITAL", "2000000")
    monkeypatch.setenv("DAILY_LIVE_POSITIONS", "2")
    limits = LiveLimits.from_env()
    assert limits.enabled and limits.capital == 2_000_000 and limits.positions == 2
    monkeypatch.delenv("DAILY_LIVE_ENABLED")
    assert LiveLimits.from_env().enabled is False


def test_cli_live_execute_refuses_when_not_armed(tmp_path, monkeypatch, capsys):
    from scripts.daily_paper import build_parser, cmd_execute
    from src.config import Settings

    monkeypatch.delenv("DAILY_LIVE_ENABLED", raising=False)
    settings = Settings(kis_cano="12345678", kis_appkey="k", kis_appsecret="s")
    args = build_parser().parse_args(["execute", "--mode", "live", "--live-dir", str(tmp_path)])
    assert cmd_execute(args, settings) == 0          # returns before any network call
    assert "not armed" in capsys.readouterr().out
