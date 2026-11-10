r"""Build a point-in-time universe from KRX market caps (removes survivorship bias).

Runs in the separate pykrx environment, NOT the project .venv (pykrx pins
pandas<3, the project uses pandas 3):

    uv venv tools\krx-venv --python 3.13
    uv pip install --python tools\krx-venv\Scripts\python.exe pykrx
    tools\krx-venv\Scripts\python.exe scripts\fetch_krx_universe.py

Needs a (free) data.krx.co.kr account in .env as KRX_ID / KRX_PW.

For each rebalance date (first trading day of every year by default) it
stores the top-N common shares by market cap per market, including
companies that were later delisted, to data/daily/universe_history.csv:
    as_of,market,rank,symbol,name,market_cap
"""

import argparse
import csv
import os
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> None:
    """Minimal .env reader (this venv has no python-dotenv); never overrides."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def rebalance_dates(start_year: int, end: date, freq: str) -> list[date]:
    months = {"yearly": (1,), "quarterly": (1, 4, 7, 10), "monthly": tuple(range(1, 13))}[freq]
    return [date(y, m, 1) for y in range(start_year, end.year + 1) for m in months
            if date(y, m, 1) <= end]


def is_common_share(symbol: str, name: str) -> bool:
    return len(symbol) == 6 and symbol.endswith("0") and "스팩" not in name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start-year", type=int, default=2016)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--freq", choices=["yearly", "quarterly", "monthly"], default="yearly")
    parser.add_argument("--top", type=int, default=100, help="symbols kept per market and date")
    parser.add_argument("--out", default=str(ROOT / "data" / "daily" / "universe_history.csv"))
    args = parser.parse_args(argv)

    load_env(ROOT / ".env")
    if not os.environ.get("KRX_ID") or not os.environ.get("KRX_PW"):
        raise SystemExit("KRX_ID / KRX_PW missing: add your data.krx.co.kr login to .env")
    from pykrx import stock  # logs in on import, so only after the env is loaded

    rows = []
    for first in rebalance_dates(args.start_year, args.end, args.freq):
        for market in ("KOSPI", "KOSDAQ"):
            frame, day = None, first
            for _ in range(10):  # first trading day on/after the 1st
                frame = stock.get_market_cap_by_ticker(day.strftime("%Y%m%d"), market=market)
                if frame is not None and not frame.empty and frame["시가총액"].sum() > 0:
                    break
                day += timedelta(days=1)
            if frame is None or frame.empty:
                print(f"{first} {market}: no data", file=sys.stderr)
                continue
            ranked = frame.sort_values("시가총액", ascending=False)
            kept = 0
            for symbol, row in ranked.iterrows():
                name = stock.get_market_ticker_name(symbol)
                if not is_common_share(symbol, str(name)):
                    continue
                kept += 1
                rows.append([day.isoformat(), market, kept, symbol, name, int(row["시가총액"])])
                if kept >= args.top:
                    break
            print(f"{day} {market}: {kept} symbols", file=sys.stderr)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["as_of", "market", "rank", "symbol", "name", "market_cap"])
        writer.writerows(rows)
    print(f"wrote {len(rows)} rows to {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
