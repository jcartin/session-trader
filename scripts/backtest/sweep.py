"""Tune a strategy on one window and judge the best settings on the next.

Usage:
    python scripts/backtest/sweep.py --strategy breakout_retest --store data \\
        --tune 2026-09-02:2026-10-30 --test 2026-11-02:2026-12-05 \\
        --universe data/phase0/q2_universe.csv --top 20 \\
        --spreads data/phase0/q3_microstructure.csv --out runs

Every combination in ``GRID`` runs on the tuning window. Combinations with at
least ``MIN_TUNE_TRADES`` trades are ranked by expectancy in R; the top
``KEEP`` and the default parameters then run on the test window, and only
those test runs count (backtester.md section 8). The summary records how many
combinations were tried. Reads only local files.
"""

from __future__ import annotations

import argparse
import itertools
import json
import multiprocessing as mp
import sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from run_backtest import measured_spreads, top_symbols

from session_trader.backtest.config import BacktestConfig, SpreadConfig
from session_trader.backtest.data import MarketData, load_sessions
from session_trader.backtest.engine import run_backtest
from session_trader.backtest.report import metrics, write_run
from session_trader.signals.breakout_retest import BreakoutRetestParams
from session_trader.signals.swing_trendline import SwingTrendlineParams

# bar_minutes -> vol_window, so the volatility window spans about an hour or more
VOL_WINDOW = {1: 30, 5: 12}
GRIDS = {
    "swing_trendline": {
        "bar_minutes": [1, 5],
        "pivot_k": [2, 3, 5],
        "min_strength": [0.05, 0.2, 0.5],
        "stop_buffer_pct": [0.003, 0.01],
    },
    "breakout_retest": {
        "confirm": ["rejection", "retest_high", "breakout_high"],
        "bar_minutes": [1, 5],
        "pivot_k": [2, 3],
        "target_r": [1.5, 2.5],
        "retest_tol_pct": [0.003, 0.01],
    },
    # second round (0.2.0): stop-distance floors and a breakout volume filter
    "breakout_retest_filters": {
        "confirm": ["retest_high", "breakout_high"],
        "bar_minutes": [1, 5],
        "target_r": [1.5, 2.5],
        "min_stop_ticks": [0, 5, 10],
        "stop_atr_mult": [0.0, 1.0],
        "min_break_rvol": [0.0, 1.5, 2.0],
    },
}
PARAMS = {
    "swing_trendline": SwingTrendlineParams,
    "breakout_retest": BreakoutRetestParams,
    "breakout_retest_filters": BreakoutRetestParams,
}
MIN_TUNE_TRADES = 30
KEEP = 3

_SESSIONS: list = []


def combos(strategy: str) -> list:
    grid = GRIDS[strategy]
    keys = list(grid)
    out = []
    for values in itertools.product(*(grid[k] for k in keys)):
        kw = dict(zip(keys, values, strict=True))
        if strategy == "swing_trendline":
            kw["vol_window"] = VOL_WINDOW[kw["bar_minutes"]]
        out.append(PARAMS[strategy](**kw))
    return out


def _run(args: tuple[BacktestConfig, date, date]) -> dict:
    cfg, start, end = args
    data = MarketData.from_sessions(_SESSIONS, start, end)
    r = run_backtest(cfg, data)
    m = metrics(r)
    exits = Counter(str(t["exit_reason"]).removeprefix("exit_rule:") for t in r.trades)
    m["exits"] = ", ".join(f"{k} {v}" for k, v in exits.most_common())
    return {"params": cfg.strategy.model_dump(), "metrics": m, "result": r}


def window(text: str) -> tuple[date, date]:
    a, b = text.split(":")
    return date.fromisoformat(a), date.fromisoformat(b)


def fmt(m: dict, key: str, spec: str = ".2f") -> str:
    v = m.get(key)
    return "n/a" if v is None else format(v, spec)


def row(label: str, keys: list[str], p: dict, m: dict) -> str:
    cells = " | ".join(str(p[k]) for k in keys)
    return (
        f"| {label} | {cells} | {m['trades']} | "
        f"{fmt(m, 'win_rate', '.1%')} | {fmt(m, 'expectancy_r')} | "
        f"{fmt(m, 'profit_factor')} | {fmt(m, 'net_pnl')} | {m.get('exits', '')} |"
    )


def header(keys: list[str]) -> str:
    cols = ["Run", *keys, "Trades", "Win", "Exp. R", "PF", "Net $", "Exits"]
    return "| " + " | ".join(cols) + " |\n" + "|---" * len(cols) + "|"


def main() -> None:
    global _SESSIONS
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--strategy", choices=sorted(GRIDS), default="swing_trendline",
                    help="which grid to sweep; breakout_retest_filters is breakout_retest's second grid")
    ap.add_argument("--store", type=Path, default=Path("data"))
    ap.add_argument("--tune", type=window, required=True)
    ap.add_argument("--test", type=window, required=True)
    ap.add_argument("--universe", type=Path, required=True)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--spreads", type=Path)
    ap.add_argument("--out", type=Path, default=Path("runs"))
    ap.add_argument("--workers", type=int, default=max(1, mp.cpu_count() - 1))
    a = ap.parse_args()

    (t0, t1), (v0, v1) = a.tune, a.test
    if v0 <= t1:
        ap.error("the test window must start after the tuning window ends")
    symbols = top_symbols(a.universe, a.top)
    spread = SpreadConfig(symbol_spread_pct=measured_spreads(a.spreads) if a.spreads else {})
    _SESSIONS = load_sessions(a.store, symbols, t0, v1)

    def cfg(p, s: date, e: date) -> BacktestConfig:
        return BacktestConfig(start=s, end=e, symbols=tuple(symbols), strategy=p, spread=spread)

    grid = combos(a.strategy)
    params_cls = PARAMS[a.strategy]
    keys = list(GRIDS[a.strategy])
    if a.strategy == "swing_trendline":
        keys.insert(2, "vol_window")
    ctx = mp.get_context("fork")
    with ctx.Pool(a.workers) as pool:
        tuned = pool.map(_run, [(cfg(p, t0, t1), t0, t1) for p in grid])
    for t in tuned:
        t.pop("result")
    eligible = [t for t in tuned if t["metrics"]["trades"] >= MIN_TUNE_TRADES
                and t["metrics"]["expectancy_r"] is not None]
    eligible.sort(key=lambda t: t["metrics"]["expectancy_r"], reverse=True)
    picks = [params_cls(**t["params"]) for t in eligible[:KEEP]]
    default = params_cls()
    with ctx.Pool(a.workers) as pool:
        tested = pool.map(_run, [(cfg(p, v0, v1), v0, v1) for p in [*picks, default]])

    lines = [
        f"# {a.strategy} sweep: tune {t0} to {t1}, test {v0} to {v1}",
        "",
        (
            f"{len(grid)} parameter combinations were evaluated on the tuning window; "
            f"the top {len(picks)} by expectancy in R (with at least {MIN_TUNE_TRADES} "
            "trades) and the defaults were run once on the test window. Only the test "
            f"rows count. {len(symbols)} symbols; realistic fills only; no halts or impact."
        ),
        "",
        "## Test window (out of sample)",
        "",
        header(keys),
    ]
    test_ids = []
    for i, t in enumerate(tested):
        d = write_run(t["result"], a.out)
        test_ids.append(d.name)
        label = f"pick {i + 1}" if i < len(picks) else "defaults"
        lines.append(row(f"{label} `{d.name}`", keys, t["params"], t["metrics"]))
    lines += ["", "## Tuning window (in sample, not for decisions)", "", header(keys)]
    for t in sorted(tuned, key=lambda t: -(t["metrics"]["expectancy_r"] or -99)):
        lines.append(row("", keys, t["params"], t["metrics"]))
    a.out.mkdir(parents=True, exist_ok=True)
    prefix = "sweep" if a.strategy == "swing_trendline" else f"sweep-{a.strategy}"
    name = f"{prefix}-{t0:%Y%m%d}-{v1:%Y%m%d}"
    (a.out / f"{name}.md").write_text("\n".join(lines) + "\n")
    (a.out / f"{name}.json").write_text(json.dumps(
        {"combinations": len(grid), "tune": tuned, "test_runs": test_ids,
         "test": [{"params": t["params"], "metrics": t["metrics"]} for t in tested]},
        indent=2, default=str))
    print(f"{len(grid)} combinations; summary in {a.out / (name + '.md')}")


if __name__ == "__main__":
    main()
