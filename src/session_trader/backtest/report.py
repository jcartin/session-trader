"""Run directory and Markdown report (backtester.md section 10).

``write_run`` creates ``<out>/<run_id>/`` with ``config.json`` (full config
and hash), ``manifest.json`` (data used), ``trades.csv``, ``fills.csv``,
``equity.csv`` and ``report.md``. The run id is derived from the config hash
and the manifest, so the same inputs always land in the same directory.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import polars as pl

from session_trader.backtest.config import BacktestConfig
from session_trader.backtest.engine import BacktestResult
from session_trader.signals.breakout_retest import BreakoutRetestParams

PRIOR_SHARE_WARN = 0.10
MIN_TRADES = 100


def run_id(result: BacktestResult) -> str:
    h = hashlib.sha256()
    h.update(result.config.config_hash().encode())
    h.update(json.dumps(result.manifest, sort_keys=True).encode())
    return f"bt-{result.config.start:%Y%m%d}-{result.config.end:%Y%m%d}-{h.hexdigest()[:10]}"


def metrics(result: BacktestResult) -> dict:
    nets = [t["net_pnl"] for t in result.trades]
    rs = [t["r_multiple"] for t in result.trades if t["r_multiple"] is not None]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    peak = result.config.starting_equity
    max_dd = max_dd_pct = 0.0
    for _, eq in result.equity_curve:
        peak = max(peak, eq)
        if peak - eq > max_dd:
            max_dd = peak - eq
            max_dd_pct = max_dd / peak * 100
    n = len(nets)
    final = result.equity_curve[-1][1] if result.equity_curve else result.config.starting_equity
    fills = len(result.fills)
    prior = result.spread_sources.get("prior", 0)
    return {
        "trades": n,
        "sessions": len(result.manifest["sessions"]),
        "win_rate": len(wins) / n if n else None,
        "expectancy_net": sum(nets) / n if n else None,
        "expectancy_r": sum(rs) / len(rs) if rs else None,
        "profit_factor": sum(wins) / -sum(losses) if losses and sum(losses) < 0 else None,
        "net_pnl": sum(nets),
        "fees": sum(t["fees"] for t in result.trades),
        "final_equity": final,
        "max_drawdown": max_dd,
        "max_drawdown_pct": max_dd_pct,
        "avg_hold_min": (
            sum(t["hold_min"] for t in result.trades if t["hold_min"] is not None) / n
            if n else None
        ),
        "prior_fill_share": prior / fills if fills else None,
        "evaluable": n >= MIN_TRADES,
    }


def _fmt(v: object, spec: str = ".2f") -> str:
    return "n/a" if v is None else format(v, spec)


def _table(title: str, counts: Counter) -> list[str]:
    if not counts:
        return [f"### {title}", "", "none", ""]
    out = [f"### {title}", "", "| Item | Count |", "|---|---|"]
    out += [f"| {k} | {v} |" for k, v in counts.most_common()]
    return out + [""]


def strategy_name(cfg: BacktestConfig) -> str:
    return "breakout_retest" if isinstance(cfg.strategy, BreakoutRetestParams) else "swing_trendline"


def render(result: BacktestResult, rid: str) -> str:
    m = metrics(result)
    cfg = result.config
    lines = [
        f"# Backtest {rid}",
        "",
        (
            f"Strategy `{strategy_name(cfg)}` params `{cfg.strategy.model_dump()}`. "
            f"Config hash `{cfg.config_hash()}`. Seed {cfg.seed}."
        ),
        (
            f"Window {cfg.start} to {cfg.end}, {m['sessions']} sessions, "
            f"{len(result.manifest['symbols'])} symbols, vendor {cfg.vendor}."
        ),
        "",
        (
            "Fill model: **realistic** only. Optimistic and pessimistic levels, market "
            "impact and LULD halt simulation are not in this build (backtester.md 11, "
            "steps 6 to 8), so treat these numbers as an upper bound."
        ),
        "",
    ]
    if not m["evaluable"]:
        lines += [f"**Not yet evaluable**: {m['trades']} trades, the floor is {MIN_TRADES}.", ""]
    if m["prior_fill_share"] is not None and m["prior_fill_share"] > PRIOR_SHARE_WARN:
        lines += [
            (
                f"**Spread mostly assumed**: {m['prior_fill_share']:.0%} of fills were "
                "priced from the universe prior, not a measured spread."
            ),
            "",
        ]
    lines += [
        "## Results",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Trades | {m['trades']} |",
        f"| Win rate | {_fmt(m['win_rate'], '.1%')} |",
        f"| Expectancy per trade, net ($) | {_fmt(m['expectancy_net'])} |",
        f"| Expectancy per trade (R) | {_fmt(m['expectancy_r'])} |",
        f"| Profit factor | {_fmt(m['profit_factor'])} |",
        f"| Net P&L ($) | {_fmt(m['net_pnl'])} |",
        f"| Fees ($) | {_fmt(m['fees'])} |",
        f"| Final equity ($) | {_fmt(m['final_equity'])} |",
        f"| Max drawdown ($, %) | {_fmt(m['max_drawdown'])}, {_fmt(m['max_drawdown_pct'])} |",
        f"| Average hold (min) | {_fmt(m['avg_hold_min'], '.1f')} |",
        "",
    ]
    lines += _table("Exit reasons", Counter(t["exit_reason"] for t in result.trades))
    lines += _table("Spread source per fill", result.spread_sources)
    lines += _table("Risk rejections by rule", result.rejections)
    lines += _table("Candidate funnel", result.funnel)
    return "\n".join(lines)


def write_run(result: BacktestResult, out: Path) -> Path:
    rid = run_id(result)
    d = Path(out) / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(
        json.dumps(
            {"config_hash": result.config.config_hash(),
             "config": json.loads(result.config.model_dump_json())},
            indent=2,
        )
    )
    (d / "manifest.json").write_text(json.dumps(result.manifest, indent=2))
    if result.trades:
        pl.DataFrame(result.trades).write_csv(d / "trades.csv")
    if result.fills:
        pl.DataFrame([asdict(f) for f in result.fills]).write_csv(d / "fills.csv")
    pl.DataFrame(
        {"day": [x[0] for x in result.equity_curve], "equity": [x[1] for x in result.equity_curve]},
        schema={"day": pl.Date, "equity": pl.Float64},
    ).write_csv(d / "equity.csv")
    (d / "report.md").write_text(render(result, rid) + "\n")
    return d
