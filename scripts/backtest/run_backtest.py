"""Run a backtest over bars in the local store and write a run directory.

Usage:
    python scripts/backtest/run_backtest.py --store data --start 2026-10-01 \\
        --end 2026-11-30 --universe data/phase0/q2_universe.csv --top 20 \\
        --spreads data/phase0/q3_microstructure.csv --out runs

Reads only local files; it has no broker or network access.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date
from pathlib import Path

from session_trader.backtest.config import BacktestConfig, SpreadConfig
from session_trader.backtest.data import load_market_data
from session_trader.backtest.engine import run_backtest
from session_trader.backtest.report import metrics, write_run


def top_symbols(path: Path, n: int) -> list[str]:
    with open(path) as f:
        rows = list(csv.DictReader(f))
    rows.sort(key=lambda r: float(r["adv_dollars"]), reverse=True)
    return [r["symbol"] for r in rows[:n]]


def measured_spreads(path: Path) -> dict[str, float]:
    with open(path) as f:
        return {
            r["symbol"]: float(r["spread_median_pct"])
            for r in csv.DictReader(f)
            if r.get("spread_median_pct")
        }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", type=Path, default=Path("data"))
    ap.add_argument("--start", type=date.fromisoformat, required=True)
    ap.add_argument("--end", type=date.fromisoformat, required=True)
    ap.add_argument("--symbols", help="comma-separated symbols")
    ap.add_argument("--universe", type=Path, help="phase 0 q2_universe.csv")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--spreads", type=Path, help="phase 0 q3_microstructure.csv")
    ap.add_argument("--equity", type=float, default=5000.0)
    ap.add_argument("--out", type=Path, default=Path("runs"))
    a = ap.parse_args()

    if a.symbols:
        symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    elif a.universe:
        symbols = top_symbols(a.universe, a.top)
    else:
        ap.error("give --symbols or --universe")
    spread = SpreadConfig(symbol_spread_pct=measured_spreads(a.spreads) if a.spreads else {})
    cfg = BacktestConfig(
        start=a.start, end=a.end, symbols=tuple(symbols), starting_equity=a.equity, spread=spread
    )
    data = load_market_data(a.store, symbols, a.start, a.end, cfg.vendor)
    result = run_backtest(cfg, data)
    d = write_run(result, a.out)
    m = metrics(result)
    print(f"run {d.name}: {m['trades']} trades over {m['sessions']} sessions -> {d / 'report.md'}")


if __name__ == "__main__":
    main()
