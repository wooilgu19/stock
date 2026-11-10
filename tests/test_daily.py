from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from src.backtest import CostModel
from src.daily.backtest import (
    DailyConfig, Panel, Signals, equal_weight_benchmark, metrics, run_daily_backtest,
)
from src.daily.data import DailyBar, fetch_daily, fetch_universe, read_bars, update_cache, write_bars
from src.daily.strategies import STRATEGIES, donchian, momentum_rotation, rsi, rsi_reversion, trend_ma

NO_COSTS = CostModel(commission_rate=0, sell_tax_rate=0)
NO_SLEEP = lambda seconds: None  # noqa: E731


# ---------- data ----------

def kis_row(d: date, close: float) -> dict:
    return {"stck_bsop_date": d.strftime("%Y%m%d"), "stck_oprc": str(close), "stck_hgpr": str(close),
            "stck_lwpr": str(close), "stck_clpr": str(close), "acml_vol": "10", "acml_tr_pbmn": "100"}


class FakeDailyClient:
    """Serves 250 consecutive days, at most 100 rows per call, newest first."""

    def __init__(self):
        self.days = [date(2024, 1, 1) + timedelta(days=i) for i in range(250)]
        self.calls = []

    def get(self, path, tr_id, params):
        self.calls.append(params)
        start = pd.Timestamp(params["FID_INPUT_DATE_1"]).date()
        end = pd.Timestamp(params["FID_INPUT_DATE_2"]).date()
        rows = [d for d in self.days if start <= d <= end][-100:]
        return {"output2": [kis_row(d, 1000 + i) for i, d in reversed(list(enumerate(rows)))]}


def test_fetch_daily_pages_backwards_and_returns_oldest_first():
    client = FakeDailyClient()
    bars = fetch_daily(client, "005930", date(2024, 1, 1), date(2024, 12, 31), sleep=NO_SLEEP)
    assert len(bars) == 250
    assert bars[0].date == date(2024, 1, 1) and bars[-1].date == client.days[-1]
    assert len(client.calls) == 3


def test_update_cache_only_fetches_missing_days(tmp_path):
    client = FakeDailyClient()
    end = client.days[-1]
    update_cache(client, "005930", tmp_path, date(2024, 1, 1), client.days[199], sleep=NO_SLEEP)
    client.calls.clear()
    added = update_cache(client, "005930", tmp_path, date(2024, 1, 1), end, sleep=NO_SLEEP)
    assert added == 50
    # re-fetches a 7-day overlap so a bar cached mid-session gets its final values
    assert client.calls[0]["FID_INPUT_DATE_1"] == client.days[199 - 7].strftime("%Y%m%d")
    assert len(read_bars(tmp_path / "005930.csv")) == 250


def test_fetch_universe_keeps_common_shares_only():
    class Client:
        def get(self, path, tr_id, params):
            return {"output": [{"mksc_shrn_iscd": "005930", "hts_kor_isnm": "Samsung"},
                               {"mksc_shrn_iscd": "005935", "hts_kor_isnm": "Samsung Pref"}]}
    universe = fetch_universe(Client(), markets={"KOSPI": "0001"}, sleep=NO_SLEEP)
    assert universe == [("005930", "Samsung", "KOSPI")]


def test_fetch_retries_transient_errors():
    class Flaky(FakeDailyClient):
        def __init__(self):
            super().__init__()
            self.failures = 2

        def get(self, path, tr_id, params):
            if self.failures:
                self.failures -= 1
                raise RuntimeError("EGW00201")
            return super().get(path, tr_id, params)
    bars = fetch_daily(Flaky(), "005930", date(2024, 1, 1), date(2024, 1, 31), sleep=NO_SLEEP)
    assert len(bars) == 31


def test_bars_round_trip_csv(tmp_path):
    bars = [DailyBar(date(2024, 1, 2), 1, 2, 0.5, 1.5, 10, 100)]
    write_bars(tmp_path / "x.csv", bars)
    assert read_bars(tmp_path / "x.csv") == bars


# ---------- backtester ----------

def make_panel(opens: dict, volumes: dict | None = None) -> Panel:
    index = pd.bdate_range("2024-01-01", periods=len(next(iter(opens.values()))))
    o = pd.DataFrame(opens, index=index, dtype=float)
    v = pd.DataFrame(volumes, index=index, dtype=float) if volumes else o * 0 + 100
    return Panel(open=o, high=o.copy(), low=o.copy(), close=o.copy(), volume=v)


def scripted(entries: dict, exits: dict | None = None, score: dict | None = None):
    def strategy(panel):
        entry = pd.DataFrame(False, index=panel.close.index, columns=panel.close.columns)
        exit_ = entry.copy()
        for s, days in entries.items():
            entry.iloc[days, entry.columns.get_loc(s)] = True
        for s, days in (exits or {}).items():
            exit_.iloc[days, exit_.columns.get_loc(s)] = True
        sc = pd.DataFrame({s: float((score or {}).get(s, 0.0)) for s in panel.close.columns},
                          index=panel.close.index)
        return Signals(entry, exit_, sc)
    return strategy


def test_signal_at_close_fills_at_next_open():
    panel = make_panel({"A": [100, 110, 120, 130, 140]})
    result = run_daily_backtest(panel, scripted({"A": [0]}, {"A": [2]}),
                                DailyConfig(initial_cash=1_000, max_positions=1, costs=NO_COSTS))
    [trade] = result.trades
    assert (trade.entry_price, trade.exit_price, trade.shares) == (110, 130, 9)
    assert trade.entry_date == panel.close.index[1].date()
    assert trade.net_pnl == 180
    assert result.equity.iloc[-1] == pytest.approx(1_000 + 180)


def test_costs_are_charged_on_both_legs_and_tax_on_sell():
    costs = CostModel(commission_rate=0.001, sell_tax_rate=0.002)
    panel = make_panel({"A": [100, 100, 100, 100]})
    result = run_daily_backtest(panel, scripted({"A": [0]}, {"A": [1]}),
                                DailyConfig(initial_cash=10_000, max_positions=1, costs=costs))
    [trade] = result.trades
    assert trade.shares == 99
    assert trade.net_pnl == pytest.approx(-(9_900 * 0.001 + 9_900 * 0.001 + 9_900 * 0.002))


def test_slots_limit_open_positions():
    panel = make_panel({"A": [100] * 4, "B": [100] * 4, "C": [100] * 4})
    result = run_daily_backtest(panel, scripted({"A": [0], "B": [0], "C": [0]}),
                                DailyConfig(initial_cash=10_000, max_positions=2, costs=NO_COSTS))
    assert result.exposure.iloc[-1] == pytest.approx(1.0)
    assert result.trades == []  # still open at the end, valued at close


def test_ranking_picks_highest_scores():
    panel = make_panel({"A": [100, 100, 200], "B": [100, 100, 100], "C": [100, 100, 100]})
    strat = scripted({"A": [0], "B": [0], "C": [0]}, exits={"A": [1], "B": [1], "C": [1]},
                     score={"A": 1, "B": 3, "C": 2})
    result = run_daily_backtest(panel, strat, DailyConfig(initial_cash=10_000, max_positions=2,
                                                          costs=NO_COSTS))
    assert sorted(t.symbol for t in result.trades) == ["B", "C"]


def test_stop_loss_and_max_hold():
    panel = make_panel({"A": [100, 100, 90, 89, 88, 88]})
    stop = run_daily_backtest(panel, scripted({"A": [0]}),
                              DailyConfig(initial_cash=1_000, max_positions=1, stop_loss_pct=5,
                                          costs=NO_COSTS))
    assert [(t.reason, t.exit_price) for t in stop.trades] == [("stop", 89)]

    panel = make_panel({"A": [100] * 6})
    timed = run_daily_backtest(panel, scripted({"A": [0]}),
                               DailyConfig(initial_cash=1_000, max_positions=1, max_hold_days=2,
                                           costs=NO_COSTS))
    # enter Tue open, held at Tue+Wed closes, exit Thu open
    assert timed.trades[0].reason == "time" and timed.trades[0].hold_days == 2


def test_halted_day_is_not_traded():
    panel = make_panel({"A": [100, 100, 105, 110]}, volumes={"A": [100, 0, 100, 100]})
    result = run_daily_backtest(panel, scripted({"A": [0]}, {"A": [2]}),
                                DailyConfig(initial_cash=1_000, max_positions=1, costs=NO_COSTS))
    assert result.trades == []  # entry day halted -> order dropped; exit signal finds nothing


def test_start_end_window_and_metrics():
    panel = make_panel({"A": list(range(100, 120))})
    result = run_daily_backtest(panel, scripted({"A": [5]}), DailyConfig(costs=NO_COSTS),
                                start=panel.close.index[3], end=panel.close.index[15])
    assert result.equity.index[0] == panel.close.index[3]
    assert len(result.equity) == 13
    m = metrics(result)
    assert m.total_return > 0 and m.max_drawdown <= 0
    bench = equal_weight_benchmark(panel, start=panel.close.index[3])
    assert bench.iloc[0] == 1.0 and bench.iloc[-1] == pytest.approx(119 / 103)


def test_config_validation():
    with pytest.raises(ValueError):
        DailyConfig(max_positions=0)
    with pytest.raises(ValueError):
        DailyConfig(stop_loss_pct=150)


# ---------- strategies ----------

def random_panel(seed=0, days=400, symbols=("A", "B", "C")):
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2020-01-01", periods=days)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (days, len(symbols))), axis=0)),
                         index=index, columns=list(symbols))
    return Panel(open=close.shift(1).fillna(close), high=close * 1.01, low=close * 0.99,
                 close=close, volume=close * 0 + 1000)


@pytest.mark.parametrize("name", sorted(STRATEGIES))
def test_strategies_do_not_look_ahead(name):
    """Changing the future must not change any past signal."""
    panel = random_panel()
    cut = 300
    frames = [f.copy() for f in (panel.open, panel.high, panel.low, panel.close, panel.volume)]
    for frame in frames[:4]:
        frame.iloc[cut:] *= 3
    a, b = STRATEGIES[name]()(panel), STRATEGIES[name]()(Panel(*frames))
    for x, y in ((a.entry, b.entry), (a.exit, b.exit)):
        pd.testing.assert_frame_equal(x.iloc[:cut], y.iloc[:cut])


def test_strategies_produce_trades_on_random_walk():
    panel = random_panel(days=600)
    for factory in (trend_ma, donchian, rsi_reversion, momentum_rotation):
        result = run_daily_backtest(panel, factory(), DailyConfig(max_positions=2))
        assert result.trades, factory.__name__


def test_rsi_bounds():
    close = pd.DataFrame({"A": [1, 2, 3, 4, 5, 4, 3, 4, 5, 6.0]})
    r = rsi(close, 2).dropna()
    assert ((r >= 0) & (r <= 100)).all().all()
    assert rsi(pd.DataFrame({"A": [1, 2, 3, 4.0]}), 2).iloc[-1, 0] == 100


def test_strategy_parameter_validation():
    with pytest.raises(ValueError):
        trend_ma(fast=60, slow=20)
    with pytest.raises(ValueError):
        donchian(entry_n=0)


# ---------- point-in-time universe ----------

def write_history(path, rows):
    import csv as _csv
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = _csv.writer(handle)
        writer.writerow(["as_of", "market", "rank", "symbol", "name", "market_cap"])
        writer.writerows(rows)


def test_eligibility_follows_snapshots(tmp_path):
    from src.daily.universe import eligibility, history_symbols, read_history

    a, b, c = "000010", "000020", "000030"
    path = tmp_path / "h.csv"
    write_history(path, [["2024-01-03", "KOSPI", 1, a, "a", 9], ["2024-01-03", "KOSPI", 2, b, "b", 8],
                         ["2024-01-08", "KOSPI", 1, b, "b", 9], ["2024-01-08", "KOSPI", 2, c, "c", 8]])
    index = pd.bdate_range("2024-01-02", periods=6)  # Tue 2 .. Tue 9
    elig = eligibility(read_history(path), index, [a, b, c])
    assert not elig.iloc[0].any()                       # before first snapshot
    assert elig.loc["2024-01-05"].tolist() == [True, True, False]
    assert elig.loc["2024-01-09"].tolist() == [False, True, True]
    assert history_symbols(path, top=1) == [a, b]


def test_eligible_blocks_entries_but_not_exits():
    panel = make_panel({"A": [100, 100, 100, 100, 100]})
    elig = pd.DataFrame({"A": [True, False, False, False, False]}, index=panel.close.index)
    result = run_daily_backtest(panel, scripted({"A": [0, 2]}, {"A": [1]}),
                                DailyConfig(initial_cash=1_000, max_positions=1, costs=NO_COSTS),
                                eligible=elig)
    assert len(result.trades) == 1          # day-0 entry allowed, its exit allowed
    assert result.exposure.iloc[-1] == 0    # day-2 entry blocked (no longer a member)


def test_benchmark_uses_previous_close_membership():
    panel = make_panel({"A": [100, 110, 121], "B": [100, 50, 25]})
    elig = pd.DataFrame({"A": [True, True, True], "B": [False, False, False]},
                        index=panel.close.index)
    bench = equal_weight_benchmark(panel, eligible=elig)
    assert bench.iloc[-1] == pytest.approx(1.21)


def test_position_is_closed_at_last_close_when_history_ends():
    panel = make_panel({"A": [100, 100, 120, np.nan, np.nan], "B": [100] * 5})
    result = run_daily_backtest(panel, scripted({"A": [0]}),
                                DailyConfig(initial_cash=1_000, max_positions=1, costs=NO_COSTS))
    [trade] = result.trades
    assert (trade.reason, trade.exit_price) == ("delisted", 120)
    assert trade.exit_date == panel.close.index[3].date()
    assert result.equity.iloc[-1] == pytest.approx(1_000 + 10 * 20)


def test_halted_holding_is_valued_at_last_close():
    panel = make_panel({"A": [100, 100, 130, np.nan, 140]})
    result = run_daily_backtest(panel, scripted({"A": [0]}),
                                DailyConfig(initial_cash=1_000, max_positions=1, costs=NO_COSTS))
    assert result.equity.iloc[3] == pytest.approx(1_000 + 10 * 30)  # NaN day keeps 130
    assert result.trades == []
