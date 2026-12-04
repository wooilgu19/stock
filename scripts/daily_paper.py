r"""Daily swing strategy runner: local forward test, KIS 모의투자, or small live.

    .venv\Scripts\python.exe scripts\daily_paper.py plan       # after close (16:30)
    .venv\Scripts\python.exe scripts\daily_paper.py execute    # next morning (08:40)
    .venv\Scripts\python.exe scripts\daily_paper.py report

Modes (--mode, default $DAILY_PAPER_MODE or auto):
  auto   kis if 모의투자 credentials exist, else local.
  local  자체 모의매매: no broker. ``plan`` first settles the pending plan at
         the next trading day's open into data/daily/local/, then plans the
         next open. ``execute`` has nothing to do.
  kis    KIS 모의투자 server (needs KIS_PAPER_APPKEY/APPSECRET/CANO).
  live   소액 실전 on the real account (KIS_APPKEY/APPSECRET/CANO), see
         src/daily/live.py for the safety layers. ``plan`` is read-only and
         always allowed; ``execute`` sends real orders only when
         DAILY_LIVE_ENABLED=true and data/daily/live/STOP does not exist.
         ``plan`` also runs the local ledger alongside, for comparison.
``plan --dry-run`` plans against an empty account and changes nothing.
"""

import argparse
import csv
import os
import sys
import traceback
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.api.kis_rest import KISOrderExecutor, KISOrderStatusProvider, KISRestClient  # noqa: E402
from src.backtest import CostModel  # noqa: E402
from src.config import Settings  # noqa: E402  (loads .env)
from src.daily.backtest import DailyConfig, load_panel  # noqa: E402
from src.daily.data import fetch_daily, read_bars, update_cache  # noqa: E402
from src.daily.live import (  # noqa: E402
    LiveLimits, apply_loss_stop, order_blocker, send_blockers, strategy_account, strategy_book,
)
from src.daily.local_paper import (  # noqa: E402
    Ledger, append_trades, mark_to_market, record_equity, settle,
)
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
CALENDAR_SYMBOL = "005930"       # its daily bars tell which days were trading days


@dataclass(frozen=True)
class Broker:
    """One KIS account the orders go to: 모의투자 or the real account."""

    name: str
    client: KISRestClient
    account: str
    product: str
    paper: bool
    directory: Path


def paper_ready(settings: Settings) -> bool:
    try:
        settings.validate_for_broker_paper()
        return True
    except ValueError:
        return False


def quotes_client(settings: Settings) -> KISRestClient:
    return KISRestClient(settings.kis_base_url, settings.kis_appkey, settings.kis_appsecret)


def broker_for(mode: str, args, settings: Settings, quotes: KISRestClient | None = None) -> Broker:
    if mode == "kis":
        if not paper_ready(settings):
            raise SystemExit("kis mode needs 모의투자 credentials (KIS_PAPER_APPKEY/APPSECRET/CANO)")
        client = KISRestClient(settings.kis_paper_base_url, settings.kis_paper_appkey,
                               settings.kis_paper_appsecret)
        return Broker("모의투자", client, settings.kis_paper_cano, settings.kis_paper_acnt_prdt_cd,
                      True, Path(args.paper_dir))
    try:
        settings.validate_for_live()
    except ValueError as exc:
        raise SystemExit(f"live mode: {exc}") from exc
    if "openapivts" in settings.kis_base_url:
        raise SystemExit("live mode: KIS_BASE_URL points at the 모의투자 server")
    # One client per app key: KIS issues one token per key per minute, so the
    # quotes refresh and the account calls must share it.
    return Broker("실전", quotes or quotes_client(settings), settings.kis_cano,
                  settings.kis_acnt_prdt_cd, False, Path(args.live_dir))


def resolve_mode(args, settings: Settings) -> str:
    if args.mode == "auto":
        return "kis" if paper_ready(settings) else "local"
    return args.mode


def costs_of(args) -> CostModel:
    return CostModel(commission_rate=args.commission, sell_tax_rate=args.sell_tax)


def make_plan(args, history, panel, account: AccountSnapshot, entry_dates, now,
              positions: int | None = None, capital: float | None = None) -> Plan:
    cfg = DailyConfig(max_positions=positions or args.positions, costs=costs_of(args))
    return build_plan(panel, STRATEGIES[args.strategy](), account, cfg,
                      eligible=eligibility(history, panel.close.index, panel.symbols),
                      capital=capital, band=args.band, entry_dates=entry_dates, now=now)


def print_plan(plan: Plan, path: Path) -> None:
    print(f"signal date {plan.signal_date} | sizing equity {plan.sizing_equity:,} | "
          f"cash {plan.cash:,} | holdings {plan.holdings or '-'}")
    if not plan.orders:
        print("no orders for the next open")
    for o in plan.orders:
        print(f"  {o.side:4} {o.symbol} x{o.quantity:<5} limit {o.limit_price:>9,}  "
              f"(close {o.ref_close:,.0f}, {o.reason})")
    print(f"wrote {path}")


def load_market(args, settings: Settings, extra_symbols, now: datetime,
                quotes: KISRestClient | None = None):
    """(history, panel) for the latest universe members plus ``extra_symbols``,
    refreshing the cache first; drops today's bar while the market is open."""
    history = read_history(args.history, args.top)
    latest = history["as_of"].max()
    members = set(history.loc[history["as_of"] == latest, "symbol"])
    symbols = sorted(members | set(extra_symbols))
    if not args.no_refresh:
        quotes = quotes or quotes_client(settings)
        for symbol in symbols:
            update_cache(quotes, symbol, args.dir, date(2016, 1, 1), now.date())
    panel = load_panel(args.dir, symbols)
    if panel.close.index[-1].date() == now.date() and now.time() < CLOSE_FINAL:
        # today's bar is still forming: decide on yesterday's close instead
        panel = type(panel)(*(f.iloc[:-1] for f in (panel.open, panel.high, panel.low,
                                                     panel.close, panel.volume)))
        print("market not closed yet: using the previous close", file=sys.stderr)
    return history, panel


# ---------- plan ----------

def cmd_plan(args, settings: Settings) -> int:
    now = datetime.now(KST)
    if args.dry_run:
        history, panel = load_market(args, settings, (), now)
        plan = make_plan(args, history, panel, AccountSnapshot(args.capital, {}), {}, now,
                         capital=args.capital)
        out_dir = Path(args.paper_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"plan_{plan.signal_date.replace('-', '')}_dry.json"
        path.write_text(plan.to_json(), encoding="utf-8")
        print(f"dry run: empty account of {args.capital:,.0f}, nothing recorded", file=sys.stderr)
        print_plan(plan, path)
        return 0
    mode = resolve_mode(args, settings)
    if mode == "local":
        return plan_local(args, settings, now)
    if mode == "live":
        quotes = quotes_client(settings)
        failed = False
        try:
            result = plan_live(args, settings, now, quotes)
        except (Exception, SystemExit):  # broker_for raises SystemExit on bad credentials
            # a real-account problem must not cost the local ledger its day
            traceback.print_exc()
            print("LIVE PLAN FAILED: no new live plan written")
            result, failed = 1, True
        if not args.no_local:
            print("--- local ledger (comparison) ---")
            # the live run refreshes the bars; if it failed they may be old
            plan_local(args, settings, now, quotes=quotes, refresh=failed)
        return result
    return plan_kis(args, settings, now)


def plan_local(args, settings: Settings, now: datetime, quotes=None, refresh=True) -> int:
    local_dir = Path(args.local_dir)
    ledger_path = local_dir / "ledger.json"
    ledger = Ledger.load(ledger_path, args.capital)
    pending = None
    if ledger.pending_plan:
        pending = Plan.from_json((local_dir / ledger.pending_plan).read_text(encoding="utf-8"))
    extra = set(ledger.holdings) | ({o.symbol for o in pending.orders} if pending else set())
    if not refresh:
        args = argparse.Namespace(**{**vars(args), "no_refresh": True})
    history, panel = load_market(args, settings, extra, now, quotes)

    if pending is not None:
        day, rows = settle(ledger, pending, panel, costs_of(args))
        if day is None:
            print(f"local: plan {pending.signal_date} waits for the next trading day; nothing new")
            record_equity(local_dir / "equity.csv", mark_to_market(ledger, panel))
            ledger.save(ledger_path)
            return 0
        append_trades(local_dir / "trades.csv", rows)
        for r in rows:
            print(f"  settled {r['trade_date']} {r['side']:4} {r['symbol']} x{r['quantity']} "
                  f"{r['status']} open {r.get('open_price') or '-'} limit {r['limit_price']}")
        ledger.pending_plan = None

    plan = make_plan(args, history, panel, ledger.snapshot(), ledger.entry_dates(), now,
                     capital=args.capital)
    name = f"plan_{plan.signal_date.replace('-', '')}.json"
    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / name).write_text(plan.to_json(), encoding="utf-8")
    ledger.pending_plan = name
    equity = mark_to_market(ledger, panel)
    record_equity(local_dir / "equity.csv", equity)
    ledger.save(ledger_path)
    print(f"local ledger {equity['date']}: equity {equity['equity']:,} (cash {equity['cash']:,}, "
          f"holdings {equity['holdings_value']:,}) {equity['positions']}")
    print_plan(plan, local_dir / name)
    return 0


def plan_kis(args, settings: Settings, now: datetime) -> int:
    broker = broker_for("kis", args, settings)
    journal_path = broker.directory / "journal.csv"
    journal = read_journal(journal_path)
    account = fetch_account(broker.client, broker.account, broker.product, paper_trading=True)
    reconcile(broker, journal, Path(args.dir))
    write_journal(journal_path, journal)
    history, panel = load_market(args, settings, set(account.holdings), now)
    plan = make_plan(args, history, panel, account, entry_dates_from_journal(journal), now,
                     capital=args.capital)
    broker.directory.mkdir(parents=True, exist_ok=True)
    path = broker.directory / f"plan_{plan.signal_date.replace('-', '')}.json"
    path.write_text(plan.to_json(), encoding="utf-8")
    print_plan(plan, path)
    return 0


def plan_live(args, settings: Settings, now: datetime, quotes: KISRestClient) -> int:
    limits = LiveLimits.from_env()
    broker = broker_for("live", args, settings, quotes)
    journal_path = broker.directory / "journal.csv"
    journal = read_journal(journal_path)
    reconcile(broker, journal, Path(args.dir))
    write_journal(journal_path, journal)
    account = fetch_account(broker.client, broker.account, broker.product, paper_trading=False)
    book = strategy_book(journal, costs_of(args))
    history, panel = load_market(args, settings, set(book.holdings), now, quotes)
    snapshot, equity = strategy_account(account, book, panel.close.ffill().iloc[-1], limits)
    plan = make_plan(args, history, panel, snapshot,
                     {s: d for s, (_, _, d) in book.holdings.items()}, now,
                     positions=limits.positions)
    stopped = apply_loss_stop(plan, equity, limits)
    broker.directory.mkdir(parents=True, exist_ok=True)
    path = broker.directory / f"plan_{plan.signal_date.replace('-', '')}.json"
    path.write_text(plan.to_json(), encoding="utf-8")
    armed = "ARMED" if not send_blockers(limits, broker.directory) else "not armed"
    print(f"소액 실전 [{armed}] strategy equity {equity:,.0f} / capital {limits.capital:,.0f} "
          f"(realized {book.realized_pnl:+,.0f}) | {limits.positions} slots")
    if stopped:
        print(f"  LOSS STOP: equity is {limits.capital - equity:,.0f} below capital; buys dropped")
    print_plan(plan, path)
    return 0


# ---------- execute ----------

def latest_plan(out_dir: Path) -> Path | None:
    plans = sorted(p for p in out_dir.glob("plan_*.json") if not p.stem.endswith("_dry"))
    return plans[-1] if plans else None


def require_fresh_plan(client, plan: Plan, today: date) -> None:
    """Refuse a real-money plan that is not from the last completed session
    (a failed or missed 16:30 run leaves an older plan as the newest file).
    Asks KIS because the bar cache is stale in exactly that case; fails closed."""
    try:
        bars = fetch_daily(client, CALENDAR_SYMBOL, today - timedelta(days=20), today)
    except Exception as exc:
        raise SystemExit(f"cannot check the plan date, nothing sent: {exc}") from exc
    sessions = [b.date for b in bars if b.date < today]
    if not sessions:
        raise SystemExit("cannot check the plan date, nothing sent: no daily bars")
    if plan.signal_date != max(sessions).isoformat():
        raise SystemExit(f"plan {plan.signal_date} is not from the last session "
                         f"{max(sessions)}; nothing sent")


def cmd_execute(args, settings: Settings) -> int:
    mode = resolve_mode(args, settings)
    if mode == "local":
        print("local mode: orders are settled at the next plan run; nothing to execute")
        return 0
    limits = LiveLimits.from_env()
    broker = broker_for(mode, args, settings)
    if not broker.paper:
        blockers = send_blockers(limits, broker.directory)
        if blockers:
            print("소액 실전 not armed, nothing sent: " + "; ".join(blockers))
            return 0
    now = datetime.now(KST)
    path = latest_plan(broker.directory)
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

    if not plan.orders:
        print(f"[{broker.name}] plan {plan.signal_date} has no orders; nothing sent")
        return 0
    if not broker.paper:
        require_fresh_plan(broker.client, plan, now.date())  # --force does not skip this

    journal_path = broker.directory / "journal.csv"
    journal = read_journal(journal_path)
    if not broker.paper:
        account = fetch_account(broker.client, broker.account, broker.product, paper_trading=False)
        book = strategy_book(journal, costs_of(args))
    sent = {(r["signal_date"], r["symbol"], r["side"]) for r in journal if r.get("order_id")}
    executor = KISOrderExecutor(broker.client, broker.account, broker.product,
                                paper_trading=broker.paper)
    today = now.date().isoformat()
    for o in sorted(plan.orders, key=lambda o: o.side != "sell"):  # sells first
        key = (plan.signal_date, o.symbol, o.side)
        if key in sent:
            continue  # idempotent re-runs (e.g. a 09:01 retry after an 08:40 rejection)
        row = {"signal_date": plan.signal_date, "trade_date": today, "symbol": o.symbol,
               "side": o.side, "quantity": o.quantity, "limit_price": o.limit_price,
               "ref_close": o.ref_close, "reason": o.reason}
        blocker = None
        if not broker.paper:
            sent_today = sum(1 for r in journal if r.get("trade_date") == today and r.get("order_id"))
            blocker = order_blocker(o, limits, sent_today, account, book)
        if blocker:
            row["status"], row["error"] = "blocked", blocker
        else:
            try:
                row["order_id"] = executor.submit(OrderRequest(
                    symbol=o.symbol, side=Side.BUY if o.side == "buy" else Side.SELL,
                    quantity=o.quantity, price=o.limit_price,
                    strategy_id=f"daily-{args.strategy}", signal_strength=1.0))
                row["status"] = "submitted"
            except Exception as exc:  # log and keep going; a retry run can resend it
                row["status"], row["error"] = "error", str(exc)[:200]
        journal = [r for r in journal if (r["signal_date"], r["symbol"], r["side"]) != key
                   or r.get("order_id")] + [row]
        print(f"  [{broker.name}] {o.side:4} {o.symbol} x{o.quantity} @{o.limit_price:,} -> "
              f"{row.get('order_id') or row.get('error')}")
        write_journal(journal_path, journal)
    return 0


def reconcile(broker: Broker, journal: list[dict], daily_dir: Path) -> None:
    pending = [r for r in journal if r.get("order_id") and r.get("status") in ("submitted", "")]
    if not pending:
        return
    first = min(date.fromisoformat(r["trade_date"]) for r in pending)
    provider = KISOrderStatusProvider(broker.client, broker.account, broker.product,
                                      paper_trading=broker.paper)
    updates = provider.fetch(first, datetime.now(KST).date())

    def open_lookup(symbol: str, trade_date: str) -> float | None:
        for bar in read_bars(daily_dir / f"{symbol}.csv"):
            if bar.date.isoformat() == trade_date:
                return bar.open
        return None

    changed = apply_fills(journal, updates, open_lookup)
    print(f"reconciled {changed} order(s)", file=sys.stderr)


# ---------- report ----------

def report_local(args) -> int:
    local_dir = Path(args.local_dir)
    equity_path, trades_path = local_dir / "equity.csv", local_dir / "trades.csv"
    if not equity_path.exists():
        print("local ledger is empty (run plan first)")
        return 0
    with open(equity_path, encoding="utf-8", newline="") as handle:
        equity = list(csv.DictReader(handle))
    trades = []
    if trades_path.exists():
        with open(trades_path, encoding="utf-8", newline="") as handle:
            trades = list(csv.DictReader(handle))
    last = float(equity[-1]["equity"])
    print(f"자체 모의매매 {equity[0]['date']} ~ {equity[-1]['date']}: equity {last:,.0f} "
          f"({last / args.capital - 1:+.2%} vs capital {args.capital:,.0f})")
    filled = [t for t in trades if t["status"] == "filled"]
    closed = [t for t in filled if t["side"] == "sell" and t.get("realized_pnl")]
    wins = sum(float(t["realized_pnl"]) > 0 for t in closed)
    print(f"orders {len(trades)} | filled {len(filled)} | not filled {len(trades) - len(filled)} | "
          f"closed trades {len(closed)} (wins {wins}) | realized "
          f"{sum(float(t['realized_pnl']) for t in closed):+,.0f}")
    for row in equity[-10:]:
        print(f"  {row['date']} equity {float(row['equity']):>12,.0f}  {row['positions']}")
    for t in trades[-10:]:
        print(f"  {t['trade_date']} {t['side']:4} {t['symbol']} x{t['quantity']} {t['status']} "
              f"open {t.get('open_price') or '-'} pnl {t.get('realized_pnl') or '-'}")
    return 0


def report_journal(directory: Path, title: str) -> int:
    journal = read_journal(directory / "journal.csv")
    if not journal:
        print(f"{title}: journal is empty")
        return 0
    filled = [r for r in journal if r.get("status") == "filled" and r.get("slippage_pct")]
    print(f"{title}: orders {len(journal)} | filled "
          f"{sum(r.get('status') == 'filled' for r in journal)} | errors "
          f"{sum(r.get('status') == 'error' for r in journal)} | blocked "
          f"{sum(r.get('status') == 'blocked' for r in journal)} | unfilled/cancelled "
          f"{sum(r.get('status') in ('cancelled', 'rejected') for r in journal)}")
    if filled:
        slips = [float(r["slippage_pct"]) for r in filled]
        print(f"slippage vs open (positive = worse than backtest): mean "
              f"{sum(slips) / len(slips):+.3f}% max {max(slips):+.3f}% over {len(slips)} fills")
    for r in journal[-15:]:
        print(f"  {r['trade_date']} {r['side']:4} {r['symbol']} x{r['quantity']} "
              f"{r.get('status', '')} fill {r.get('fill_price') or '-'} open "
              f"{r.get('open_price') or '-'} slip {r.get('slippage_pct') or '-'} {r.get('error') or ''}")
    return 0


def cmd_report(args, settings: Settings) -> int:
    mode = resolve_mode(args, settings)
    if mode == "local":
        return report_local(args)
    if mode == "live":
        report_journal(Path(args.live_dir), "소액 실전")
        print("--- local ledger (comparison) ---")
        return report_local(args)
    return report_journal(Path(args.paper_dir), "모의투자")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Daily swing strategy runner")
    parser.add_argument("command", choices=["plan", "execute", "report"])
    parser.add_argument("--mode", choices=["auto", "local", "kis", "live"],
                        default=os.getenv("DAILY_PAPER_MODE", "auto").strip() or "auto",
                        help="default: $DAILY_PAPER_MODE or auto (kis with 모의투자 keys, else local)")
    parser.add_argument("--strategy", choices=sorted(STRATEGIES), default="rsi2")
    parser.add_argument("--positions", type=int, default=5, help="local/kis slots (live: .env)")
    parser.add_argument("--capital", type=float, default=10_000_000,
                        help="local/kis sizing cap (default 10M as backtested; live: .env)")
    parser.add_argument("--band", type=float, default=0.05,
                        help="limit price distance from the reference close (default 5%%)")
    parser.add_argument("--history", default="data/daily/universe_history.csv")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--dir", default="data/daily")
    parser.add_argument("--paper-dir", default="data/daily/paper")
    parser.add_argument("--local-dir", default="data/daily/local")
    parser.add_argument("--live-dir", default="data/daily/live")
    parser.add_argument("--commission", type=float, default=0.000176923)
    parser.add_argument("--sell-tax", type=float, default=0.0020)
    parser.add_argument("--dry-run", action="store_true", help="plan: ignore any account")
    parser.add_argument("--no-refresh", action="store_true", help="plan: use cached bars as-is")
    parser.add_argument("--no-local", action="store_true",
                        help="live plan: skip the local comparison ledger")
    parser.add_argument("--force", action="store_true", help="execute: skip date/time guards")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    return {"plan": cmd_plan, "execute": cmd_execute, "report": cmd_report}[args.command](args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
