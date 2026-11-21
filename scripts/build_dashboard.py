r"""Build dashboard/index.html: the daily trading dashboard (local file only).

    .venv\Scripts\python.exe scripts\build_dashboard.py

Reads cached data only (no KIS calls): daily bars, the point-in-time universe,
the local / live ledgers and the latest recording log. It is re-run after each
16:30 plan by scripts/daily_paper.ps1. The output embeds account and trade data,
so it is gitignored and meant to be opened locally, not published.
"""

import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.daily.backtest import (  # noqa: E402
    DailyConfig, apply_universe, equal_weight_benchmark, load_panel, metrics, run_daily_backtest,
)
from src.daily.live import LiveLimits  # noqa: E402
from src.daily.strategies import rsi, rsi_reversion  # noqa: E402
from src.daily.universe import eligibility, read_history  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
DAILY = ROOT / "data" / "daily"
TEMPLATE = ROOT / "dashboard" / "trading_template.html"
OUTPUT = ROOT / "dashboard" / "index.html"


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _num(value, digits=2):
    if value is None or (isinstance(value, float) and not np.isfinite(value)):
        return None
    return round(float(value), digits)


def _series(s: pd.Series, digits=2) -> list:
    return [[d.strftime("%Y-%m-%d"), _num(v, digits)] for d, v in s.items() if np.isfinite(v)]


def latest_plan(directory: Path) -> dict | None:
    plans = sorted(p for p in directory.glob("plan_*.json") if not p.stem.endswith("_dry"))
    return json.loads(plans[-1].read_text(encoding="utf-8")) if plans else None


def recording_status() -> dict:
    logs = sorted((ROOT / "logs").glob("record_2*.log"))
    if not logs:
        return {}
    path = logs[-1]
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    status = [line for line in text if "status cycles=" in line]
    screener = next((line for line in text if "screener symbols=" in line), "")
    last = status[-1] if status else ""
    lag = re.search(r"lag=(\d+)s", last)
    errors = re.search(r"errors=(\d+)", last)
    lags = [int(m.group(1)) for line in status
            if (m := re.search(r"lag=(\d+)s", line)) and "09:" <= line[11:16] < "15:20"]
    return {
        "file": path.name, "last_line_time": last[:19],
        "errors": int(errors.group(1)) if errors else None,
        "lag": int(lag.group(1)) if lag else None,
        "max_session_lag": max(lags) if lags else None,
        "screener": screener.split("screener symbols=")[-1].strip() if screener else "",
    }


def build_data() -> dict:
    history = read_history(DAILY / "universe_history.csv", 30)
    latest = history["as_of"].max()
    members_df = history[history["as_of"] == latest]
    names = dict(zip(members_df["symbol"], members_df["name"]))
    markets = dict(zip(members_df["symbol"], members_df["market"]))
    members = sorted(names)

    # ---- signal radar on today's members ----
    panel = load_panel(DAILY, members)
    close = panel.close
    day = close.index[-1]
    r2 = rsi(close, 2)
    sma200 = close.rolling(200).mean()
    sma5 = close.rolling(5).mean()
    change = close.pct_change(fill_method=None) * 100
    signals = rsi_reversion()(panel)
    radar = []
    for s in members:
        c = close.at[day, s]
        if not np.isfinite(c):
            continue
        dist = (c / sma200.at[day, s] - 1) * 100 if np.isfinite(sma200.at[day, s]) else None
        rv = r2.at[day, s]
        if bool(signals.entry.at[day, s]):
            state = "entry"
        elif dist is not None and dist > 0 and np.isfinite(rv) and rv < 25:
            state = "near"
        elif dist is not None and dist <= 0:
            state = "downtrend"
        else:
            state = "watch"
        radar.append({
            "symbol": s, "name": names.get(s, s), "market": markets.get(s, ""),
            "close": _num(c, 0), "change": _num(change.at[day, s]), "rsi2": _num(rv, 1),
            "dist200": _num(dist, 1), "above5": bool(c > sma5.at[day, s]) if np.isfinite(sma5.at[day, s]) else None,
            "state": state,
            "spark": [_num(v, 0) for v in close[s].iloc[-30:].tolist()],
        })

    # ---- market breadth (members as of today) ----
    window = close.iloc[-260:]
    above = (window > sma200.iloc[-260:]).where(sma200.iloc[-260:].notna())
    breadth = (above.sum(axis=1) / above.notna().sum(axis=1) * 100).dropna()
    today_change = change.loc[day].dropna()
    ew = equal_weight_benchmark(panel, start=window.index[0]) * 100

    # ---- backtest (point-in-time universe, holdout) ----
    full_symbols = sorted(history["symbol"].unique())
    full = load_panel(DAILY, full_symbols)
    elig = eligibility(history, full.close.index, full.symbols)
    bt = run_daily_backtest(full, rsi_reversion(), DailyConfig(), start="2023-01-01", eligible=elig)
    bench = equal_weight_benchmark(full, start="2023-01-01", eligible=elig)
    m = metrics(bt)
    b_years = (bench.index[-1] - bench.index[0]).days / 365.25
    b_ret = bench.pct_change().dropna()
    bench_m = {
        "cagr": _num(((bench.iloc[-1] / bench.iloc[0]) ** (1 / b_years) - 1) * 100),
        "mdd": _num((bench / bench.cummax() - 1).min() * 100),
        "sharpe": _num(b_ret.mean() / b_ret.std() * np.sqrt(252)),
    }
    eq = bt.equity / bt.equity.iloc[0] * 100
    bench_idx = bench / bench.iloc[0] * 100

    # ---- ledgers ----
    local_dir, live_dir = DAILY / "local", DAILY / "live"
    ledger = json.loads((local_dir / "ledger.json").read_text(encoding="utf-8")) \
        if (local_dir / "ledger.json").exists() else None
    limits = LiveLimits.from_env() if _load_env() else LiveLimits()
    live_plan = latest_plan(live_dir)
    held_names = {s: names.get(s, s) for s in (ledger or {}).get("holdings", {})}

    return {
        "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "as_of": day.strftime("%Y-%m-%d"),
        "universe_as_of": latest.strftime("%Y-%m-%d"),
        "names": {**names, **held_names},
        "radar": radar,
        "breadth": {
            "series": _series(breadth, 1),
            "up": int((today_change > 0).sum()), "down": int((today_change < 0).sum()),
            "flat": int((today_change == 0).sum()),
            "avg_change": _num(today_change.mean()),
            "ew_index": _series(ew, 2),
        },
        "backtest": {
            "start": eq.index[0].strftime("%Y-%m-%d"),
            "strategy": _series(eq, 2), "benchmark": _series(bench_idx, 2),
            "metrics": {"cagr": _num(m.cagr * 100), "mdd": _num(m.max_drawdown * 100),
                        "sharpe": _num(m.sharpe), "trades": m.trades,
                        "win": _num(m.win_rate * 100, 1), "avg": _num(m.avg_trade_return * 100),
                        "hold": _num(m.avg_hold_days, 1), "exposure": _num(m.exposure * 100, 0)},
            "bench": bench_m,
        },
        "local": {
            "ledger": ledger, "plan": latest_plan(local_dir),
            "equity": _read_csv(local_dir / "equity.csv"),
            "trades": _read_csv(local_dir / "trades.csv")[-20:],
        },
        "live": {
            "enabled": limits.enabled, "stop_file": (live_dir / "STOP").exists(),
            "capital": limits.capital, "positions": limits.positions,
            "max_loss": limits.max_loss, "max_order": limits.max_order_value,
            "plan": live_plan, "journal": _read_csv(live_dir / "journal.csv")[-20:],
        },
        "recording": recording_status(),
    }


def _load_env() -> bool:
    try:
        from dotenv import load_dotenv
        return bool(load_dotenv(ROOT / ".env"))
    except ImportError:
        return False


def main() -> int:
    data = build_data()
    template = TEMPLATE.read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    OUTPUT.write_text(template.replace("/*__DATA__*/null", payload), encoding="utf-8")
    print(f"wrote {OUTPUT} (as of {data['as_of']}, {len(data['radar'])} symbols)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
