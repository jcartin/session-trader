"""Fetch one-minute bars from Alpaca into the local Parquet store.

Usage:
    python scripts/ingest/fetch_minute_bars.py --symbols ABCD,EFGH --days 20
    python scripts/ingest/fetch_minute_bars.py --universe data/phase0/q2_universe.csv --top 20 --days 20
    python scripts/ingest/fetch_minute_bars.py --symbols ABCD --start 2026-11-02 --end 2026-11-27

Writes data/raw/alpaca/bars_1m/<SYMBOL>/<YYYY-MM>.parquet (docs/data-layer.md
section 1). Safe to re-run: existing bars are merged, not duplicated.
Read-only against Alpaca: it only calls the historical market-data API.
"""

from __future__ import annotations

import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from session_trader.marketdata.alpaca import AlpacaBars
from session_trader.marketdata.store import session_dates, write_minute_bars


def month_chunks(start: date, end: date) -> list[tuple[date, date]]:
    out, d = [], start
    while d <= end:
        nxt = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
        out.append((d, min(end, nxt - timedelta(days=1))))
        d = nxt
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--symbols", help="comma-separated")
    src.add_argument("--universe", type=Path, help="phase 0 q2_universe.csv")
    ap.add_argument("--top", type=int, default=20, help="with --universe: first N rows")
    ap.add_argument("--days", type=int, default=20, help="calendar-day lookback when no --start")
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--root", type=Path, default=Path("data"))
    ap.add_argument("--feed", choices=["sip", "iex"], help="overrides ALPACA_FEED")
    a = ap.parse_args()

    if a.symbols:
        symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    else:
        with a.universe.open() as f:
            symbols = [r["symbol"] for r in csv.DictReader(f)][: a.top]
    end = a.end or datetime.now(UTC).date()
    start = a.start or end - timedelta(days=a.days)

    vendor = AlpacaBars(a.feed)
    print(f"feed={vendor.feed.value} {len(symbols)} symbols {start}..{end} -> {a.root}")
    for sym in symbols:
        total, days = 0, set()
        for s, e in month_chunks(start, end):
            df = vendor.minute_bars([sym], s, e)
            write_minute_bars(df, a.root)
            total += len(df)
            days.update(session_dates(df))
        print(f"  {sym}: {total} bars over {len(days)} sessions")


if __name__ == "__main__":
    main()
