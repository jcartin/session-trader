"""Fetch split-adjusted daily bars from Alpaca into the local Parquet store.

Usage:
    python scripts/ingest/fetch_daily_bars.py --universe data/phase0/q2_universe.csv --top 60
    python scripts/ingest/fetch_daily_bars.py --symbols ABCD,EFGH --start 2021-01-01

Writes data/raw/alpaca/bars_1d_split/<SYMBOL>.parquet (docs/data-layer.md
section 1.1). The whole history is re-fetched each time, because a new split
changes every earlier adjusted price. Read-only against Alpaca: it only calls
the historical market-data API.
"""

from __future__ import annotations

import argparse
import csv
from datetime import UTC, date, datetime
from pathlib import Path

from session_trader.marketdata.alpaca import AlpacaBars
from session_trader.marketdata.store import session_dates, write_daily_bars


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--symbols", help="comma-separated")
    src.add_argument("--universe", type=Path, help="phase 0 q2_universe.csv")
    ap.add_argument("--top", type=int, default=60, help="with --universe: first N rows")
    ap.add_argument("--start", type=date.fromisoformat, default=date(2021, 1, 1))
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
    vendor = AlpacaBars(a.feed)
    print(f"feed={vendor.feed.value} {len(symbols)} symbols {a.start}..{end} -> {a.root}")
    for sym in symbols:
        df = vendor.daily_bars([sym], a.start, end)
        write_daily_bars(df, a.root)
        days = session_dates(df)
        span = f"{days[0]}..{days[-1]}" if days else "none"
        print(f"  {sym}: {len(df)} daily bars {span}")


if __name__ == "__main__":
    main()
