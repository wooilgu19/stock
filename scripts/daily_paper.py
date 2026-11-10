r"""Daily swing paper trading on the KIS 모의투자 server (see src/daily/paper.py).

    .venv\Scripts\python.exe scripts\daily_paper.py plan       # after close (16:30)
    .venv\Scripts\python.exe scripts\daily_paper.py execute    # next morning (08:40)
    .venv\Scripts\python.exe scripts\daily_paper.py report     # fills vs open

``plan`` without 모의투자 credentials (KIS_PAPER_APPKEY/APPSECRET/CANO) runs
as a dry run against an empty account of --capital.  ``execute`` refuses to
run without them.  Market data always uses the real-server KIS_* keys
(read-only quotes); orders and balances use the 모의투자 keys only.
"""

import argparse
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.api.kis_rest import KISOrderExecutor, KISOrderStatusProvider, KISRestClient  # noqa: E402
from src.backtest import CostModel  # noqa: E402
from src.config import Settings  # noqa: E402
from src.daily.backtest import DailyConfig, load_panel  # noqa: E402
from src.daily.data import read_bars, update_cache  # noqa: E402
from src.daily.paper import (  # noqa: E402
    AccountSnapshot, Plan, apply_fills, build_plan, entry_dates_from_journal, fetch_account,
    read_journal, write_journal,
)
from src.daily.strategies import STRATEGIES  # noqa: E402
from src.daily.universe import eligibility, read_history  # noqa: E402
from src.models import OrderRequest, Side  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
CLOSE_FINAL = time(15, 40)       # daily bar is final after the close + closing auction
# Orders must reach the opening auction (or the first minutes after it) to
# fill near the open the backtest assumes; a run delayed past this window
# (PC asleep at 08:40, StartWhenAvailable firing at noon) skips the day.
EXECUTE_WINDOW = (time(8, 30), time(9, 10))


def paper_ready(settings: Settings) -> bool:
    try:
        settings.validate_for_broker_paper()
        return True
    except ValueError:
        return False


def paper_client(settings: Settings) -> KISRestClient:
    return KISRestClient(settings.kis_paper_base_url, settings.kis_paper_appkey,
                         settings.kis_paper_appsecret)


def cmd_plan(args, settings: Settings) -> int:
    now = datetime.now(KST)
    out_dir = Path(args.paper_dir)
    journal_path = out_dir / "journal.csv"
    journal = read_journal(journal_path)
    live = paper_ready(settings) and not args.dry_run

    if live:
        broker = paper_client(settings)
        account = fetch_account(broker, settings.kis_paper_cano, settings.kis_paper_acnt_prdt_cd)
        reconcile(broker, settings, journal, Path(args.dir))
        write_journal(journal_path, journal)
    else:
        print("dry run: no 모의투자 credentials (or --dry-run); empty account of "
              f"{args.capital:,.0f}", file=sys.stderr)
        account = AccountSnapshot(cash=args.capital, holdings={})

    history = read_history(args.history, args.top)
    latest = history["as_of"].max()
    members = sorted(history.loc[history["as_of"] == latest, "symbol"])
    symbols = sorted(set(members) | set(account.holdings))

    if not args.no_refresh:
        quotes = KISRestClient(settings.kis_base_url, settings.kis_appkey, settings.kis_appsecret)
        for symbol in symbols:
            update_cache(quotes, symbol, args.dir, date(2016, 1, 1), now.date())
    panel = load_panel(args.dir, symbols)
    if panel.close.index[-1].date() == now.date() and now.time() < CLOSE_FINAL:
        # today's bar is still forming: decide on yesterday's close instead
        panel = type(panel)(*(f.iloc[:-1] for f in (panel.open, panel.high, panel.low,
                                                     panel.close, panel.volume)))
        print("market not closed yet: using the previous close", file=sys.stderr)

    strategy = STRATEGIES[args.strategy]()
    cfg = DailyConfig(max_positions=args.positions,
                      costs=CostModel(commission_rate=args.commission, sell_tax_rate=args.sell_tax))
    plan = build_plan(panel, strategy, account, cfg,
                      eligible=eligibility(history, panel.close.index, panel.symbols),
                      capital=args.capital, band=args.band,
                      entry_dates=entry_dates_from_journal(journal), now=now)

    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"plan_{plan.signal_date.replace('-', '')}{'_dry' if not live else ''}.json"
    (out_dir / name).write_text(plan.to_json(), encoding="utf-8")
    print(f"signal date {plan.signal_date} | sizing equity {plan.sizing_equity:,} | "
          f"cash {plan.cash:,} | holdings {plan.holdings or '-'}")
    if not plan.orders:
        print("no orders for the next open")
    for o in plan.orders:
        print(f"  {o.side:4} {o.symbol} x{o.quantity:<5} limit {o.limit_price:>9,}  "
              f"(close {o.ref_close:,.0f}, {o.reason})")
    print(f"wrote {out_dir / name}")
    return 0


def latest_plan(out_dir: Path) -> Path | None:
    plans = sorted(p for p in out_dir.glob("plan_*.json") if not p.stem.endswith("_dry"))
    return plans[-1] if plans else None


def cmd_execute(args, settings: Settings) -> int:
    if not paper_ready(settings):
        raise SystemExit("execute needs 모의투자 credentials (KIS_PAPER_APPKEY/APPSECRET/CANO)")
    now = datetime.now(KST)
    out_dir = Path(args.paper_dir)
    path = latest_plan(out_dir)
    if path is None:
        print("no plan to execute")
        return 0
    plan = Plan.from_json(path.read_text(encoding="utf-8"))
    signal_day = date.fromisoformat(plan.signal_date)
    if not args.force:
        if now.date() <= signal_day:
            raise SystemExit(f"plan {plan.signal_date} is for the next trading day, not today")
        if now.date() - signal_day > timedelta(days=5):
            raise SystemExit(f"plan {plan.signal_date} is stale (more than 5 days old)")
        if now.weekday() >= 5 or not EXECUTE_WINDOW[0] <= now.time() <= EXECUTE_WINDOW[1]:
            raise SystemExit("outside the 08:30-09:10 weekday order window; skipping today")

    journal_path = out_dir / "journal.csv"
    journal = read_journal(journal_path)
    sent = {(r["signal_date"], r["symbol"], r["side"]) for r in journal if r.get("order_id")}
    executor = KISOrderExecutor(paper_client(settings), settings.kis_paper_cano,
                                settings.kis_paper_acnt_prdt_cd, paper_trading=True)
    ordered = sorted(plan.orders, key=lambda o: o.side != "sell")  # sells first
    for o in ordered:
        key = (plan.signal_date, o.symbol, o.side)
        if key in sent:
            continue  # idempotent re-runs (e.g. a 09:01 retry after an 08:40 rejection)
        row = {"signal_date": plan.signal_date, "trade_date": now.date().isoformat(),
               "symbol": o.symbol, "side": o.side, "quantity": o.quantity,
               "limit_price": o.limit_price, "ref_close": o.ref_close, "reason": o.reason}
        try:
            row["order_id"] = executor.submit(OrderRequest(
                symbol=o.symbol, side=Side.BUY if o.side == "buy" else Side.SELL,
                quantity=o.quantity, price=o.limit_price, strategy_id=f"daily-{args.strategy}",
                signal_strength=1.0))
            row["status"] = "submitted"
        except Exception as exc:  # log and keep going; a retry run can resend it
            row["status"], row["error"] = "error", str(exc)[:200]
        journal = [r for r in journal if (r["signal_date"], r["symbol"], r["side"]) != key
                   or r.get("order_id")] + [row]
        print(f"  {o.side:4} {o.symbol} x{o.quantity} @{o.limit_price:,} -> "
              f"{row.get('order_id') or row.get('error')}")
        write_journal(journal_path, journal)
    return 0


def reconcile(broker: KISRestClient, settings: Settings, journal: list[dict], daily_dir: Path) -> None:
    pending = [r for r in journal if r.get("order_id") and r.get("status") in ("submitted", "")]
    if not pending:
        return
    first = min(date.fromisoformat(r["trade_date"]) for r in pending)
    provider = KISOrderStatusProvider(broker, settings.kis_paper_cano,
                                      settings.kis_paper_acnt_prdt_cd, paper_trading=True)
    updates = provider.fetch(first, datetime.now(KST).date())

    def open_lookup(symbol: str, trade_date: str) -> float | None:
        for bar in read_bars(daily_dir / f"{symbol}.csv"):
            if bar.date.isoformat() == trade_date:
                return bar.open
        return None

    changed = apply_fills(journal, updates, open_lookup)
    print(f"reconciled {changed} order(s)", file=sys.stderr)


def cmd_report(args, settings: Settings) -> int:
    journal = read_journal(Path(args.paper_dir) / "journal.csv")
    if not journal:
        print("journal is empty")
        return 0
    filled = [r for r in journal if r.get("status") == "filled" and r.get("slippage_pct")]
    print(f"orders {len(journal)} | filled {sum(r.get('status') == 'filled' for r in journal)} | "
          f"errors {sum(r.get('status') == 'error' for r in journal)} | "
          f"unfilled/cancelled {sum(r.get('status') in ('cancelled', 'rejected') for r in journal)}")
    if filled:
        slips = [float(r["slippage_pct"]) for r in filled]
        print(f"slippage vs open (positive = worse than backtest): mean {sum(slips) / len(slips):+.3f}% "
              f"max {max(slips):+.3f}% over {len(slips)} fills")
    for r in journal[-15:]:
        print(f"  {r['trade_date']} {r['side']:4} {r['symbol']} x{r['quantity']} "
              f"{r.get('status', '')} fill {r.get('fill_price') or '-'} open {r.get('open_price') or '-'} "
              f"slip {r.get('slippage_pct') or '-'} {r.get('error') or ''}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Daily swing paper trading (KIS 모의투자)")
    parser.add_argument("command", choices=["plan", "execute", "report"])
    parser.add_argument("--strategy", choices=sorted(STRATEGIES), default="rsi2")
    parser.add_argument("--positions", type=int, default=5)
    parser.add_argument("--capital", type=float, default=10_000_000,
                        help="cap on the equity used for sizing (default 10M, as backtested)")
    parser.add_argument("--band", type=float, default=0.05,
                        help="limit price distance from the reference close (default 5%%)")
    parser.add_argument("--history", default="data/daily/universe_history.csv")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--dir", default="data/daily")
    parser.add_argument("--paper-dir", default="data/daily/paper")
    parser.add_argument("--commission", type=float, default=0.000176923)
    parser.add_argument("--sell-tax", type=float, default=0.0020)
    parser.add_argument("--dry-run", action="store_true", help="plan: ignore the paper account")
    parser.add_argument("--no-refresh", action="store_true", help="plan: use cached bars as-is")
    parser.add_argument("--force", action="store_true", help="execute: skip date/time guards")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    return {"plan": cmd_plan, "execute": cmd_execute, "report": cmd_report}[args.command](args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
