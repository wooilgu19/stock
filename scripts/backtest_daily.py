r"""Backtest a daily swing strategy on cached bars (data/daily, see fetch_daily.py).

Signals use data up to day t's close; orders fill at day t+1's open.

Examples:
    .venv\Scripts\python.exe scripts\backtest_daily.py trend --start 2016-06-01 --end 2022-12-31
    .venv\Scripts\python.exe scripts\backtest_daily.py donchian -p entry_n=55 -p exit_n=20
    .venv\Scripts\python.exe scripts\backtest_daily.py rsi2 --max-hold 10 --stop 8
"""

import argparse
import csv
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.backtest import CostModel  # noqa: E402
from src.daily.backtest import (  # noqa: E402
    DailyConfig, equal_weight_benchmark, load_panel, metrics, run_daily_backtest, series_metrics,
)
from src.daily.strategies import STRATEGIES  # noqa: E402
from src.daily.universe import eligibility, read_history  # noqa: E402


def _param(text: str) -> tuple[str, float]:
    key, _, value = text.partition("=")
    if not key or not value:
        raise argparse.ArgumentTypeError(f"expected key=value, got {text!r}")
    number = float(value)
    return key, int(number) if number.is_integer() else number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Daily swing backtest (no DB writes)")
    parser.add_argument("strategy", choices=sorted(STRATEGIES))
    parser.add_argument("-p", "--param", type=_param, action="append", default=[],
                        help="strategy parameter, e.g. -p fast=20 (see src/daily/strategies.py)")
    parser.add_argument("--dir", default="data/daily")
    parser.add_argument("--symbols", nargs="+", help="default: data/daily/universe.csv")
    parser.add_argument("--history", nargs="?", const="data/daily/universe_history.csv",
                        help="point-in-time universe (fetch_krx_universe.py); entries only "
                             "from members as of each day")
    parser.add_argument("--top", type=int, default=30,
                        help="with --history: members per market per snapshot (default 30)")
    parser.add_argument("--start", default="2016-06-01")
    parser.add_argument("--end", default=None)
    parser.add_argument("--positions", type=int, default=5)
    parser.add_argument("--cash", type=float, default=10_000_000)
    parser.add_argument("--stop", type=float, default=None, help="stop loss %% below entry")
    parser.add_argument("--max-hold", type=int, default=None, help="max holding days (bars)")
    parser.add_argument("--commission", type=float, default=0.000176923)
    parser.add_argument("--sell-tax", type=float, default=0.0020)
    parser.add_argument("--trades-csv")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    history = read_history(args.history, args.top) if args.history else None
    if args.symbols:
        symbols = args.symbols
    elif history is not None:
        symbols = sorted(history["symbol"].unique())
    else:
        with open(Path(args.dir) / "universe.csv", encoding="utf-8", newline="") as handle:
            symbols = [row["symbol"] for row in csv.DictReader(handle)]

    factory = STRATEGIES[args.strategy]
    params = dict(args.param)
    unknown = set(params) - set(inspect.signature(factory).parameters)
    if unknown:
        parser.error(f"unknown parameter(s) for {args.strategy}: {sorted(unknown)}")
    try:
        strategy = factory(**params)
        config = DailyConfig(initial_cash=args.cash, max_positions=args.positions,
                             stop_loss_pct=args.stop, max_hold_days=args.max_hold,
                             costs=CostModel(commission_rate=args.commission,
                                             sell_tax_rate=args.sell_tax))
    except ValueError as exc:
        parser.error(str(exc))

    panel = load_panel(args.dir, symbols)
    eligible = None
    if history is not None:
        missing = sorted(set(symbols) - set(panel.symbols))
        if missing:
            print(f"  note: no cached bars for {len(missing)} member(s) (delisted or not "
                  f"fetched): {' '.join(missing[:20])}{' ...' if len(missing) > 20 else ''}")
        eligible = eligibility(history, panel.close.index, panel.symbols)
    result = run_daily_backtest(panel, strategy, config, start=args.start, end=args.end,
                                eligible=eligible)
    m = metrics(result)
    bench = equal_weight_benchmark(panel, start=args.start, end=args.end, eligible=eligible)
    b_cagr, b_mdd, b_sharpe = series_metrics(bench)

    eq = result.equity
    print(f"{args.strategy} {params} | {eq.index[0].date()} ~ {eq.index[-1].date()} | "
          f"{len(panel.symbols)} symbols, {args.positions} slots")
    print(f"  strategy : CAGR {m.cagr:+.1%}  MDD {m.max_drawdown:.1%}  Sharpe {m.sharpe:.2f}  "
          f"total {m.total_return:+.1%}")
    print(f"  benchmark: CAGR {b_cagr:+.1%}  MDD {b_mdd:.1%}  Sharpe {b_sharpe:.2f}  "
          f"(equal-weight {'point-in-time members' if eligible is not None else 'universe'}, no costs)")
    print(f"  trades {m.trades}  win {m.win_rate:.1%}  avg/trade {m.avg_trade_return:+.2%}  "
          f"hold {m.avg_hold_days:.1f}d  exposure {m.exposure:.0%}")
    yearly = eq.groupby(eq.index.year).agg(["first", "last"])
    bench_y = bench.groupby(bench.index.year).agg(["first", "last"])
    print("  year   strategy  benchmark")
    for year in yearly.index:
        s = yearly.loc[year, "last"] / yearly.loc[year, "first"] - 1
        b = bench_y.loc[year, "last"] / bench_y.loc[year, "first"] - 1
        print(f"  {year}   {s:+8.1%}  {b:+8.1%}")
    if args.trades_csv:
        with open(args.trades_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["symbol", "entry_date", "entry_price", "exit_date", "exit_price",
                             "shares", "reason", "net_pnl", "net_return"])
            for t in result.trades:
                writer.writerow([t.symbol, t.entry_date, t.entry_price, t.exit_date, t.exit_price,
                                 t.shares, t.reason, round(t.net_pnl), round(t.net_return, 5)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
