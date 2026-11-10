"""Daily OHLCV download and cache for swing (multi-day) backtests.

Source: KIS 국내주식기간별시세 (``FHKST03010100``), adjusted prices
(``FID_ORG_ADJ_PRC=0``).  One call returns at most 100 rows, newest first,
so ranges are fetched by walking the end date backwards.

Universe: KIS 시가총액 순위 (``FHPST01740000``) for KOSPI (``0001``) and
KOSDAQ (``1001``), 30 rows each, common shares only.  This is *today's*
ranking, so a backtest over past years on it has survivorship bias (it
never holds a company that later shrank or was delisted).  Treat results
as optimistic.

Cache layout (``data/`` is gitignored):
    data/daily/<symbol>.csv   date,open,high,low,close,volume,value
    data/daily/universe.csv   symbol,name,market
"""

from __future__ import annotations

import csv
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

DAILY_PATH = "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice"
DAILY_TR_ID = "FHKST03010100"
MARKET_CAP_PATH = "/uapi/domestic-stock/v1/ranking/market-cap"
MARKET_CAP_TR_ID = "FHPST01740000"
MARKETS = {"KOSPI": "0001", "KOSDAQ": "1001"}
FIELDS = ("date", "open", "high", "low", "close", "volume", "value")


class RestClient(Protocol):
    def get(self, path: str, tr_id: str, params: dict[str, str]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class DailyBar:
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    value: int

    @classmethod
    def from_kis(cls, row: dict[str, str]) -> "DailyBar":
        return cls(
            date=datetime.strptime(row["stck_bsop_date"], "%Y%m%d").date(),
            open=float(row["stck_oprc"]), high=float(row["stck_hgpr"]),
            low=float(row["stck_lwpr"]), close=float(row["stck_clpr"]),
            volume=int(row["acml_vol"]), value=int(row["acml_tr_pbmn"]),
        )


def _with_retry(call: Callable[[], dict[str, Any]], attempts: int = 5,
                sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Retry transient KIS errors such as EGW00201 (too many requests/second)."""
    for attempt in range(attempts):
        try:
            return call()
        except Exception:
            if attempt == attempts - 1:
                raise
            sleep(0.5 * (attempt + 1))
    raise AssertionError("unreachable")


def fetch_daily(client: RestClient, symbol: str, start: date, end: date,
                sleep: Callable[[float], None] = time.sleep) -> list[DailyBar]:
    """Return adjusted daily bars for ``start..end`` (inclusive), oldest first."""
    if start > end:
        return []
    bars: dict[date, DailyBar] = {}
    cursor = end
    while cursor >= start:
        params = {
            "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol,
            "FID_INPUT_DATE_1": start.strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": cursor.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0",
        }
        body = _with_retry(lambda: client.get(DAILY_PATH, DAILY_TR_ID, params), sleep=sleep)
        rows = [r for r in body.get("output2") or [] if r.get("stck_bsop_date")]
        if not rows:
            break
        page = [DailyBar.from_kis(r) for r in rows]
        for bar in page:
            if start <= bar.date <= end:
                bars[bar.date] = bar
        oldest = min(bar.date for bar in page)
        if oldest >= cursor:  # no progress; avoid an infinite loop
            break
        cursor = oldest - timedelta(days=1)
    return [bars[d] for d in sorted(bars)]


def fetch_universe(client: RestClient, markets: dict[str, str] = MARKETS,
                   sleep: Callable[[float], None] = time.sleep) -> list[tuple[str, str, str]]:
    """Top market-cap common shares per market: (symbol, name, market)."""
    universe: list[tuple[str, str, str]] = []
    for market, code in markets.items():
        params = {
            "fid_input_price_2": "", "fid_cond_mrkt_div_code": "J",
            "fid_cond_scr_div_code": "20174", "fid_div_cls_code": "0",
            "fid_input_iscd": code, "fid_trgt_cls_code": "0",
            "fid_trgt_exls_cls_code": "0", "fid_input_price_1": "", "fid_vol_cnt": "",
        }
        body = _with_retry(lambda: client.get(MARKET_CAP_PATH, MARKET_CAP_TR_ID, params), sleep=sleep)
        for row in body.get("output") or []:
            symbol = str(row.get("mksc_shrn_iscd", "")).strip()
            # Common shares end in 0; 5/7/9/K... are preferred or other classes.
            if len(symbol) == 6 and symbol.endswith("0"):
                universe.append((symbol, str(row.get("hts_kor_isnm", "")).strip(), market))
    return universe


def read_bars(path: str | Path) -> list[DailyBar]:
    path = Path(path)
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return [
            DailyBar(date=date.fromisoformat(r["date"]), open=float(r["open"]),
                     high=float(r["high"]), low=float(r["low"]), close=float(r["close"]),
                     volume=int(r["volume"]), value=int(r["value"]))
            for r in csv.DictReader(handle)
        ]


def write_bars(path: str | Path, bars: list[DailyBar]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(FIELDS)
        for b in bars:
            writer.writerow([b.date.isoformat(), b.open, b.high, b.low, b.close, b.volume, b.value])


def update_cache(client: RestClient, symbol: str, directory: str | Path, start: date,
                 end: date, sleep: Callable[[float], None] = time.sleep,
                 overlap_days: int = 7) -> int:
    """Fetch what the cache lacks plus the last ``overlap_days`` again, and
    merge; returns rows added.  The overlap overwrites a bar cached while the
    market was still open (a partial day) with its final values.

    Adjusted prices change after splits/dividends, so a full refetch
    (delete the CSV) is the safe way to refresh history after such events.
    """
    path = Path(directory) / f"{symbol}.csv"
    cached = {b.date: b for b in read_bars(path) if start <= b.date <= end}
    fetch_from = max(max(cached) - timedelta(days=overlap_days), start) if cached else start
    before = len(cached)
    for bar in fetch_daily(client, symbol, fetch_from, end, sleep=sleep):
        cached[bar.date] = bar
    write_bars(path, [cached[d] for d in sorted(cached)])
    return len(cached) - before
