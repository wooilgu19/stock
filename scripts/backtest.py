"""CLI for the offline backtester (src/backtest.py).

Never writes to data/trading.sqlite3 or Redis -- safe to run any time.

Examples:
    .venv\\Scripts\\python.exe scripts\\backtest.py
    .venv\\Scripts\\python.exe scripts\\backtest.py --symbols 005930 --short 200 --long 1000
    .venv\\Scripts\\python.exe scripts\\backtest.py --strategy lstm --model models\\lstm_20261025_seed1.pt
    # mirror the live paper settings (09:00-20:00, flatten 19:50, RiskGate limits, no costs):
    .venv\\Scripts\\python.exe scripts\\backtest.py --end 20:00 --flatten-at 19:50 \\
        --min-strength 0.60 --max-order-value 1000000 --max-daily-loss 100000 \\
        --commission 0 --sell-tax 0
"""

import argparse
import sys
from datetime import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.backtest import (  # noqa: E402
    Backtester, BacktestConfig, CostModel, format_table, iter_ticks, summarize, write_trades_csv,
)


def _clock(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected HH:MM, got {value!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backtest a tick strategy on recorded ticks (no DB writes)")
    parser.add_argument("files", nargs="*", help="tick JSONL files (default: --ticks-glob)")
    parser.add_argument("--ticks-glob", default="data/ticks/ticks_[0-9]*.jsonl")
    parser.add_argument("--symbols", nargs="+", help="only these symbols (default: all)")

    strategy = parser.add_argument_group("strategy")
    strategy.add_argument("--strategy", choices=["moving-average", "lstm", "orb"], default="moving-average")
    strategy.add_argument("--short", type=int, default=5, help="moving-average short window (ticks)")
    strategy.add_argument("--long", type=int, default=20, help="moving-average long window (ticks)")
    strategy.add_argument("--model", default="models/lstm_v1.pt", help="LSTM checkpoint")
    strategy.add_argument("--orb-end", type=_clock, default=time(9, 30),
                          help="orb: KST time the opening range closes")
    strategy.add_argument("--orb-breakout-ticks", type=int, default=0,
                          help="orb: KRX tick steps above the range high to trigger")
    strategy.add_argument("--orb-target", type=float, default=None,
                          help="orb: take profit at entry + N x range size (default: hold to close)")
    strategy.add_argument("--orb-min-range", type=float, default=0.0,
                          help="orb: skip days whose range is narrower than this %% of the low")
    strategy.add_argument("--orb-max-range", type=float, default=None,
                          help="orb: skip days whose range is wider than this %% of the low")
    strategy.add_argument("--bar", type=int, default=0,
                          help="run the strategy on N-second bars instead of raw ticks "
                               "(e.g. 60; windows then count bars)")

    execution = parser.add_argument_group("execution")
    execution.add_argument("--quantity", type=int, default=1)
    execution.add_argument("--start", type=_clock, default=time(9, 0), help="KST session start")
    execution.add_argument("--end", type=_clock, default=time(15, 30), help="KST session end")
    execution.add_argument("--flatten-at", default="15:20",
                           help="KST time to close all positions, or 'off'")
    execution.add_argument("--no-entry-before", type=_clock, default=None,
                           help="KST time before which no new position is opened")
    execution.add_argument("--min-strength", type=float, default=0.0)
    execution.add_argument("--max-order-value", type=float, default=0.0, help="0 = no limit")
    execution.add_argument("--max-daily-loss", type=float, default=0.0, help="0 = no limit")

    costs = parser.add_argument_group("costs (defaults: 한국투자증권 BanKIS online, see src/backtest.py)")
    costs.add_argument("--commission", type=float, default=0.000176923,
                       help="fee rate per leg incl. KRX/KSD fees")
    costs.add_argument("--sell-tax", type=float, default=0.0020, help="tax rate on sells")
    costs.add_argument("--slippage-ticks", type=int, default=0,
                       help="KRX tick steps against us on each fill")

    output = parser.add_argument_group("output")
    output.add_argument("--by", choices=["day", "symbol", "both"], default="both")
    output.add_argument("--trades-csv", help="write every round trip to this CSV")
    return parser


def _strategy_factory(args: argparse.Namespace):
    if args.bar < 0:
        raise ValueError("--bar cannot be negative")
    if args.strategy == "lstm":
        from src.strategies.lstm_strategy import LSTMStrategy  # heavy torch import
        def inner():
            return LSTMStrategy(model_path=args.model)
    elif args.strategy == "orb":
        from src.strategies.opening_range import OpeningRangeBreakout
        orb_kwargs = dict(range_end=args.orb_end, breakout_ticks=args.orb_breakout_ticks,
                          target_r=args.orb_target, min_range_pct=args.orb_min_range,
                          max_range_pct=args.orb_max_range)
        OpeningRangeBreakout(**orb_kwargs)  # validate early
        def inner():
            return OpeningRangeBreakout(**orb_kwargs)
    else:
        from src.strategies.moving_average import MovingAverageStrategy
        MovingAverageStrategy(short_window=args.short, long_window=args.long)  # validate early
        def inner():
            return MovingAverageStrategy(short_window=args.short, long_window=args.long)
    if not args.bar:
        return inner
    from src.strategies.bars import BarStrategy
    return lambda: BarStrategy(inner(), bar_seconds=args.bar)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = [Path(p) for p in args.files] or sorted(Path().glob(args.ticks_glob))
    if not paths:
        parser.error(f"no tick files matched {args.ticks_glob!r}")
    flatten_at = None if args.flatten_at.lower() == "off" else _clock(args.flatten_at)

    try:
        config = BacktestConfig(
            quantity=args.quantity, min_strength=args.min_strength,
            max_order_value=args.max_order_value, max_daily_loss=args.max_daily_loss,
            session_start=args.start, session_end=args.end, flatten_at=flatten_at,
            no_entry_before=args.no_entry_before,
            symbols=frozenset(args.symbols) if args.symbols else None,
            costs=CostModel(commission_rate=args.commission, sell_tax_rate=args.sell_tax,
                            slippage_ticks=args.slippage_ticks),
        )
        factory = _strategy_factory(args)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))

    print(f"backtesting {args.strategy}{f' on {args.bar}s bars' if args.bar else ''} on {len(paths)} file(s)", file=sys.stderr)
    result = Backtester(factory, config).run(iter_ticks(paths))

    print(f"days={len(result.days)} ticks={result.ticks:,} signals={result.signals:,} "
          f"rejected={dict(result.rejected)}")
    if args.by in ("day", "both"):
        print()
        print(format_table(summarize(result, key=lambda t: t.day.isoformat()), "day"))
    if args.by in ("symbol", "both"):
        print()
        print(format_table(summarize(result, key=lambda t: t.symbol), "symbol"))
    print()
    print(format_table(summarize(result), "all"))
    if args.trades_csv:
        write_trades_csv(result, args.trades_csv)
        print(f"wrote {len(result.round_trips)} round trips to {args.trades_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
