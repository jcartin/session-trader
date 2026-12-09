"""Multi-timeframe trendline study: the three questions and selection criteria.

Usage:
    python scripts/research/mtf_study.py --start 2026-09-02 --end 2026-12-05
    python scripts/research/mtf_study.py --symbols NIO,RIG --start 2026-09-02 --end 2026-12-05

Needs daily bars (scripts/ingest/fetch_daily_bars.py) for every symbol and
minute bars (scripts/ingest/fetch_minute_bars.py) for the ones to trade.
Writes to runs/mtf-<start>-<end>/: trades.csv, funnel.csv, criteria.csv
and summary.md. Research only: no orders, no broker calls.
"""

from __future__ import annotations

import argparse
import csv
import itertools
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from session_trader.signals.mtf.bars import aggregate
from session_trader.signals.mtf.criteria import measure, shuffled_daily
from session_trader.signals.mtf.entry import EntryParams
from session_trader.signals.mtf.lines import CascadeParams, LevelState
from session_trader.signals.mtf.study import load_symbol, run_symbol, trades_frame

VARIANTS = ("cascade", "unrefined", "hour_local")
GRID = {"break_tf": ("m5", "hour"), "confirm": ("retest_high", "rejection")}


def _one(args: tuple) -> tuple[list[dict], list[dict], list[dict]]:
    root, sym, start, end = args
    cp = CascadeParams()
    sd = load_symbol(root, sym, cp)
    if sd is None:
        return [], [], []
    crit = []
    for as_of in (start - timedelta(days=1), end):
        if as_of < sd.cal.days[0]:
            continue
        day = _session_on_or_before(sd.cal.days, as_of)
        c = measure(sym, sd.cal, sd.states, day, cp)
        if c is not None:
            crit.append({**asdict(c), "touch_hold_null": _null_hold(sd, day, cp)})
    if "m5" not in sd.frames:
        return [], [], crit
    trades, funnel = [], []
    for variant, (btf, conf) in itertools.product(VARIANTS, itertools.product(*GRID.values())):
        ep = EntryParams(break_tf=btf, confirm=conf)
        tr, fn = run_symbol(sd, start, end, variant, cp, ep)
        tag = {"variant": variant, "break_tf": btf, "confirm": conf}
        if tr:
            trades.extend({**r, **tag} for r in trades_frame(tr).to_dicts())
        for stage in ("in_play", "broke", "retested", "confirmed"):
            for rt, n in getattr(fn, stage).items():
                funnel.append({"symbol": sym, **tag, "root": rt, "stage": stage, "n": n})
    return trades, funnel, crit


def _null_hold(sd, as_of: date, cp: CascadeParams, seeds: int = 3) -> float | None:
    """Mean touch_hold_rate over shuffled copies of the daily bars."""
    vals = []
    for seed in range(seeds):
        d = shuffled_daily(sd.frames["day"], seed)
        fr = {"month": aggregate(d, sd.cal, "month"), "week": aggregate(d, sd.cal, "week"), "day": d}
        st = {k: LevelState(v, cp.levels[k]) for k, v in fr.items()}
        m = measure(sd.symbol, sd.cal, st, as_of, cp)
        if m is not None and m.touch_hold_rate is not None:
            vals.append(m.touch_hold_rate)
    return round(sum(vals) / len(vals), 3) if vals else None


def _session_on_or_before(days: tuple[date, ...], d: date) -> date:
    return max(x for x in days if x <= d)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--start", type=date.fromisoformat, required=True)
    ap.add_argument("--end", type=date.fromisoformat, required=True)
    ap.add_argument("--symbols", help="comma-separated; default: every symbol with daily bars")
    ap.add_argument("--root", type=Path, default=Path("data"))
    ap.add_argument("--out", type=Path)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--summarize-only", action="store_true", help="rebuild summary from CSVs")
    a = ap.parse_args()
    if a.symbols:
        syms = [s.strip().upper() for s in a.symbols.split(",")]
    else:
        syms = sorted(
            p.stem
            for p in (a.root / "raw/alpaca/bars_1d_split").glob("*.parquet")
            if not p.name.startswith(".")
        )
    out = a.out or Path("runs") / f"mtf-{a.start:%Y%m%d}-{a.end:%Y%m%d}"
    out.mkdir(parents=True, exist_ok=True)
    if a.summarize_only:
        summarize(out)
        return
    jobs = [(a.root, s, a.start, a.end) for s in syms]
    trades, funnel, crit = [], [], []
    with ProcessPoolExecutor(a.workers) as ex:
        for sym, (t, f, c) in zip(syms, ex.map(_one, jobs), strict=True):
            trades += t
            funnel += f
            crit += c
            print(f"  {sym}: {len(t)} trades over all variants")
    for name, rows in (("trades", trades), ("funnel", funnel), ("criteria", crit)):
        if rows:
            pl.DataFrame(rows, infer_schema_length=None).write_csv(out / f"{name}.csv")
    with (out / "params.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["cascade", CascadeParams().model_dump_json()])
        w.writerow(["entry_defaults", EntryParams().model_dump_json()])
    summarize(out)
    print(f"wrote {out}")


HEADLINE = {"variant": "cascade", "break_tf": "m5", "confirm": "retest_high"}


def _table(df: pl.DataFrame) -> tuple[str, str]:
    """Markdown and HTML renderings of a small frame."""
    cols = df.columns
    rows = [["" if v is None else str(v) for v in r] for r in df.iter_rows()]
    md = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    md += "".join("| " + " | ".join(r) + " |\n" for r in rows)
    ht = "<table><tr>" + "".join(f"<th>{c}</th>" for c in cols) + "</tr>"
    ht += "".join("<tr>" + "".join(f"<td>{v}</td>" for v in r) + "</tr>" for r in rows)
    return md, ht + "</table>"


def _stats(df: pl.DataFrame, by: list[str]) -> pl.DataFrame:
    return (
        df.group_by(by)
        .agg(
            pl.len().alias("trades"),
            pl.col("symbol").n_unique().alias("symbols"),
            (100 * (pl.col("r_net") > 0).mean()).round(0).alias("win_pct"),
            pl.col("r_gross").mean().round(2).alias("avg_R_gross"),
            pl.col("r_net").mean().round(2).alias("avg_R_net"),
        )
        .sort(by)
    )


def summarize(out: Path) -> None:
    """summary.md and an HTML fragment (for the chart) from the study CSVs."""
    t = pl.read_csv(out / "trades.csv")
    f = pl.read_csv(out / "funnel.csv")
    cr = pl.read_csv(out / "criteria.csv")
    head = t.filter(*(pl.col(k) == v for k, v in HEADLINE.items()))
    sections: list[tuple[str, str, pl.DataFrame]] = []
    sections.append((
        "Every rule variant",
        ("R is per trade, gross and after a 0.47% round-trip cost. All parameters are "
        "defaults; nothing was tuned, so there is no in-sample/out-of-sample split."),
        _stats(t, ["variant", "break_tf", "confirm"]),
    ))
    fh = f.filter(*(pl.col(k) == v for k, v in HEADLINE.items()))
    fun = (
        fh.group_by("root", "stage").agg(pl.col("n").sum())
        .pivot(on="stage", index="root", values="n")
        .fill_null(0)
    )
    for c in ("in_play", "broke", "retested", "confirmed"):
        if c not in fun.columns:
            fun = fun.with_columns(pl.lit(0).alias(c))
    fun = fun.select("root", "in_play", "broke", "retested", "confirmed").with_columns(
        (100 * pl.col("broke") / pl.col("in_play")).round(0).alias("break_pct"),
        (100 * pl.col("retested") / pl.col("broke")).round(0).alias("retest_pct_of_breaks"),
        (100 * pl.col("confirmed") / pl.col("retested")).round(0).alias("confirm_pct_of_retests"),
    ).sort("root")
    sections.append((
        "The three questions as a funnel (headline rule)",
        ("Lines in play are unique lines per session. Confirmed setups exceed trades when "
        "a position was already open."),
        fun,
    ))
    sections.append(("Exits (headline rule)", "", _stats(head, ["reason"])))
    sections.append((
        "By root timeframe of the traded line",
        "cascade: refined down to the hour; unrefined: the root line as drawn.",
        _stats(
            t.filter(pl.col("break_tf") == "m5", pl.col("confirm") == "retest_high"),
            ["variant", "root"],
        ),
    ))
    for col in ("structure_hour", "structure_day", "structure_week"):
        sections.append((
            f"Headline rule by {col.replace('_', ' ')} at the break (exploratory)",
            "",
            _stats(head, [col]),
        ))
    per = t.filter(pl.col("variant") == "cascade").group_by("symbol").agg(
        pl.len().alias("n"), pl.col("r_net").mean().alias("r")
    )
    pre = cr.filter(pl.col("as_of") == cr["as_of"].min())
    j = per.join(pre, on="symbol")
    measures = [
        "touch_hold_rate", "retest_rate", "break_follow_atr", "aligned_levels",
        "line_nearby_rate", "daily_atr_pct",
    ]
    rho = pl.DataFrame({
        "measure": measures,
        "spearman_vs_symbol_R": [
            round(j.select(pl.corr(m, "r", method="spearman")).item() or 0.0, 2)
            for m in measures
        ],
    })
    sections.append((
        "Do the selection measures (as of the day before the study) rank symbols by result?",
        (f"Spearman rank correlation with each symbol's mean net R over all cascade trades "
        f"({len(j)} symbols, {per['n'].sum()} trades). With this few trades per name, "
        "anything under about 0.45 in size is noise."),
        rho,
    ))
    last = cr.filter(pl.col("as_of") == cr["as_of"].max()).select(
        "symbol", "close", "daily_atr_pct", "touch_hold_rate", "touch_hold_null",
        "retest_rate", "breaks", "break_follow_atr", "aligned_levels", "line_nearby_rate",
    ).sort("symbol")
    sections.append((
        "Selection measures for every name with daily bars (latest)",
        ("touch_hold_null is the same measure on the name's own daily bars shuffled into a "
        "random order (mean of 3); a name respects its lines only if it beats its null."),
        last,
    ))
    md = [f"# Multi-timeframe trendline study: {out.name}\n"]
    ht = ['<h2>Study results</h2>']
    for title, note, df in sections:
        m, h = _table(df)
        md.append(f"## {title}\n\n{note}\n\n{m}" if note else f"## {title}\n\n{m}")
        ht.append(f"<h3>{title}</h3>" + (f'<p class="note">{note}</p>' if note else "") + h)
    (out / "summary.md").write_text("\n".join(md))
    (out / "summary.html").write_text("\n".join(ht))


if __name__ == "__main__":
    main()
