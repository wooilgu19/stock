r"""Download/refresh adjusted daily bars into data/daily/ (read-only KIS calls).

Usage:
    .venv\Scripts\python.exe scripts\fetch_daily.py                 # top-cap universe since 2016
    .venv\Scripts\python.exe scripts\fetch_daily.py --symbols 005930 000660
    .venv\Scripts\python.exe scripts\fetch_daily.py --refresh-universe

Note: KIS issues one access token per app key per minute (EGW00133); don't
run this at the same moment as the screener/collector (08:55-09:06).
"""

import argparse
import csv
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.api.kis_rest import KISRestClient  # noqa: E402
from src.config import Settings  # noqa: E402
from src.daily.data import fetch_universe, read_bars, update_cache  # noqa: E402


def _day(value: str) -> date:
    return datetime.strptime(value, "%Y%m%d").date()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch adjusted daily bars from KIS")
    parser.add_argument("--symbols", nargs="+", help="symbols to fetch (default: universe.csv)")
    parser.add_argument("--start", type=_day, default=date(2016, 1, 1), help="YYYYMMDD")
    parser.add_argument("--end", type=_day, default=date.today(), help="YYYYMMDD")
    parser.add_argument("--dir", default="data/daily")
    parser.add_argument("--history", nargs="?", const="data/daily/universe_history.csv",
                        help="fetch every symbol ever listed in this point-in-time universe")
    parser.add_argument("--top", type=int, default=None, help="with --history: rank cutoff")
    parser.add_argument("--refresh-universe", action="store_true",
                        help="re-download the KOSPI/KOSDAQ top market-cap list")
    args = parser.parse_args(argv)

    settings = Settings()
    client = KISRestClient(settings.kis_base_url, settings.kis_appkey, settings.kis_appsecret)
    directory = Path(args.dir)
    universe_path = directory / "universe.csv"

    if args.symbols:
        symbols = args.symbols
    elif args.history:
        from src.daily.universe import history_symbols
        symbols = history_symbols(args.history, args.top)
    else:
        if args.refresh_universe or not universe_path.exists():
            universe = fetch_universe(client)
            directory.mkdir(parents=True, exist_ok=True)
            with open(universe_path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["symbol", "name", "market"])
                writer.writerows(universe)
            print(f"universe: {len(universe)} symbols -> {universe_path}", file=sys.stderr)
        with open(universe_path, encoding="utf-8", newline="") as handle:
            symbols = [row["symbol"] for row in csv.DictReader(handle)]

    empty = []
    for i, symbol in enumerate(symbols, 1):
        try:
            added = update_cache(client, symbol, directory, args.start, args.end)
        except Exception as exc:  # e.g. delisted codes KIS no longer serves
            added = 0
            print(f"[{i}/{len(symbols)}] {symbol}: error {exc}", file=sys.stderr)
        if not read_bars(directory / f"{symbol}.csv"):
            empty.append(symbol)
        print(f"[{i}/{len(symbols)}] {symbol}: +{added} rows", file=sys.stderr)
    if empty:
        print(f"no data for {len(empty)} symbol(s): {' '.join(empty)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
