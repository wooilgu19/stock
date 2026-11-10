"""Point-in-time universe membership from data/daily/universe_history.csv
(built by scripts/fetch_krx_universe.py).

Each ``as_of`` snapshot lists the top market-cap common shares on that day.
A symbol is *eligible* for new entries from its snapshot date until the next
snapshot replaces the list -- so on any past day the backtest only picks
from companies that were large on that day, not from today's winners.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd


def read_history(path: str | Path, top: int | None = None) -> pd.DataFrame:
    """Rows (as_of, market, rank, symbol, name, market_cap), ``rank <= top`` per market."""
    with open(path, encoding="utf-8", newline="") as handle:
        frame = pd.DataFrame(list(csv.DictReader(handle)))
    if frame.empty:
        raise ValueError(f"universe history is empty: {path}")
    frame["as_of"] = pd.to_datetime(frame["as_of"])
    frame["rank"] = frame["rank"].astype(int)
    frame["symbol"] = frame["symbol"].astype(str).str.zfill(6)
    if top is not None:
        frame = frame[frame["rank"] <= top]
    return frame


def history_symbols(path: str | Path, top: int | None = None) -> list[str]:
    return sorted(read_history(path, top)["symbol"].unique())


def eligibility(history: pd.DataFrame, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """Boolean frame (index x columns): member of the latest snapshot on/before each day.
    Days before the first snapshot are not eligible."""
    snapshots = sorted(history["as_of"].unique())
    members = {ts: set(history.loc[history["as_of"] == ts, "symbol"]) for ts in snapshots}
    out = pd.DataFrame(False, index=index, columns=list(columns))
    for i, ts in enumerate(snapshots):
        end = snapshots[i + 1] if i + 1 < len(snapshots) else None
        rows = (index >= ts) & ((index < end) if end is not None else True)
        cols = [c for c in out.columns if c in members[ts]]
        if cols:
            out.loc[rows, cols] = True
    return out
