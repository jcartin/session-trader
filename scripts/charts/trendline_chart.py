"""Draw a swing_trendline chart to a local HTML file.

Usage:
    python scripts/charts/trendline_chart.py --demo [--seed 7] --out out/trendline.html
    python scripts/charts/trendline_chart.py --bars bars.parquet [--symbol ABCD] [--date 2026-12-01]
        --out out/trendline.html
    python scripts/charts/trendline_chart.py --store data --symbol ABCD [--date 2026-12-01]
        --out out/abcd.html

--store reads bars written by scripts/ingest/fetch_minute_bars.py (regular
session only); without --date it draws the most recent session.

--bars takes Parquet or CSV with columns ts, open, high, low, close, volume
(and symbol, if the file holds several). The output is one offline HTML file
for the operator only (design.md C15); do not publish it.
"""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

import polars as pl

from session_trader.marketdata.store import read_minute_bars, session_dates
from session_trader.signals.swing_trendline import SwingTrendlineParams, run
from session_trader.synthetic import regime_walk
from session_trader.viz.trendline_chart import ET, render_html


def load_bars(path: Path, symbol: str | None, day: date | None) -> pl.DataFrame:
    df = (
        pl.read_parquet(path)
        if path.suffix == ".parquet"
        else pl.read_csv(path, try_parse_dates=True)
    )
    if symbol is not None:
        df = df.filter(pl.col("symbol") == symbol)
    if day is not None:
        df = df.filter(pl.col("ts").dt.convert_time_zone("America/New_York").dt.date() == day)
    if df.is_empty():
        raise SystemExit("no bars after filtering")
    return df.sort("ts")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="synthetic bars")
    src.add_argument("--bars", type=Path)
    src.add_argument("--store", type=Path, help="data root, e.g. data")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--symbol")
    ap.add_argument("--date", type=date.fromisoformat)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--pivot-k", type=int, default=3)
    ap.add_argument("--min-strength", type=float, default=0.05)
    a = ap.parse_args()

    if a.demo:
        df = regime_walk(seed=a.seed)
        title = f"swing_trendline on SYNTHETIC data (seed {a.seed})"
    elif a.store:
        if not a.symbol:
            raise SystemExit("--store needs --symbol")
        df = read_minute_bars(a.store, a.symbol)
        days = session_dates(df)
        if not days:
            raise SystemExit(f"no stored bars for {a.symbol} under {a.store}")
        day = a.date or days[-1]
        df = read_minute_bars(a.store, a.symbol, day, day)
        if df.is_empty():
            raise SystemExit(
                f"no bars for {a.symbol} on {day}; stored sessions: {days[0]}..{days[-1]}"
            )
        title = f"swing_trendline: {a.symbol.upper()} {day}"
    else:
        df = load_bars(a.bars, a.symbol, a.date)
        first = df["ts"][0]
        when = first.astimezone(ET).date() if first.tzinfo else first.date()
        title = f"swing_trendline: {a.symbol or a.bars.stem} {when}"

    params = SwingTrendlineParams(pivot_k=a.pivot_k, min_strength=a.min_strength)
    cols = [df[c].to_list() for c in ("open", "high", "low", "close")]
    result = run(*cols, params=params)
    n_tr = len(result.trades)
    sub = f"{len(df)} one-minute bars, {len(result.pivots)} swing pivots, {n_tr} signal trades"
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(
        render_html(result, *cols, times=df["ts"].to_list(), title=title, subtitle=sub)
    )
    print(f"wrote {a.out} ({sub})")


if __name__ == "__main__":
    main()
