"""Research driver: cascades per session, the three questions, and outcomes.

For each symbol and session the hour-level end of every cascade (one per
root timeframe) is computed at the open and at each hourly close, using only
complete bars. A resistance line is *in play* when it is live, still holds
at hour resolution, sits above the last close and is within
``max_distance_atr`` daily ATRs of it. Each line in play gets a
``QuestionTracker`` on the session's 5-minute bars. One trade per symbol at
a time; when several lines confirm on the same bar, the one with the
highest root wins.

Variants make the comparison the research needs:
``cascade``  the refined hour-level line from each root (the method);
``unrefined`` the root line itself, never refined (does refinement help?);
``hour_local`` only the hourly line with no higher timeframe (the baseline,
close to ``breakout_retest`` run on hourly structure).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

import polars as pl

from session_trader.marketdata.store import read_daily_bars, read_minute_bars
from session_trader.signals.mtf.bars import (
    SESSION_MINUTES,
    Calendar,
    TFBars,
    aggregate,
    calendar_from_daily,
    daily_bars,
    extreme_minutes,
    intraday_bars,
)
from session_trader.signals.mtf.entry import (
    EntryParams,
    QuestionTracker,
    TradeResult,
    simulate_exit,
)
from session_trader.signals.mtf.lines import (
    HTF_LEVELS,
    CascadeParams,
    LevelState,
    LineFit,
    cascade,
    structure,
)

Variant = Literal["cascade", "unrefined", "hour_local"]
ROOT_RANK = {lv: i for i, lv in enumerate(HTF_LEVELS)}


@dataclass(slots=True)
class SymbolData:
    symbol: str
    cal: Calendar
    frames: dict[str, TFBars]
    states: dict[str, LevelState]


def load_symbol(root: Path, symbol: str, params: CascadeParams) -> SymbolData | None:
    """Daily history plus, when present, minute bars (for hour and 5-minute)."""
    daily = read_daily_bars(root, symbol)
    if daily.is_empty():
        return None
    minute = align_to_daily(read_minute_bars(root, symbol), daily)
    cal = calendar_from_daily(daily)
    day = daily_bars(daily, cal, extreme_minutes(minute) if not minute.is_empty() else None)
    frames = {
        "month": aggregate(day, cal, "month"),
        "week": aggregate(day, cal, "week"),
        "day": day,
    }
    if not minute.is_empty():
        frames["hour"] = intraday_bars(minute, cal, 60, "hour")
        frames["m5"] = intraday_bars(minute, cal, 5, "m5")
    states = {lv: LevelState(frames[lv], params.levels[lv]) for lv in HTF_LEVELS if lv in frames}
    return SymbolData(symbol, cal, frames, states)


SPLIT_GAP = 0.10


def align_to_daily(minute: pl.DataFrame, daily: pl.DataFrame) -> pl.DataFrame:
    """Put raw minute bars on the split-adjusted daily bars' price basis.

    Minute bars are stored raw and daily bars split-adjusted (data-layer.md
    1.1). For each session where the last regular-session minute close and the
    daily close differ by more than ``SPLIT_GAP`` (a split since that day),
    prices are scaled by their ratio and volume by its inverse. Other sessions
    are left alone, so ordinary print differences are not "corrected".
    """
    if minute.is_empty():
        return minute
    et = pl.col("ts").dt.convert_time_zone("America/New_York")
    m = minute.with_columns(et.dt.date().alias("_d"))
    mins = et.dt.hour().cast(pl.Int32) * 60 + et.dt.minute().cast(pl.Int32)
    rth = m.filter(mins.is_between(570, 959))
    last = rth.sort("ts").group_by("_d").agg(pl.col("close").last().alias("_mc"))
    d = daily.select(et.dt.date().alias("_d"), pl.col("close").alias("_dc"))
    f = last.join(d, on="_d").with_columns((pl.col("_dc") / pl.col("_mc")).alias("_f"))
    f = f.with_columns(
        pl.when((pl.col("_f") - 1).abs() > SPLIT_GAP).then(pl.col("_f")).otherwise(1.0).alias("_f")
    )
    m = m.join(f.select("_d", "_f"), on="_d", how="left").with_columns(pl.col("_f").fill_null(1.0))
    px = [(pl.col(c) * pl.col("_f")).alias(c) for c in ("open", "high", "low", "close")]
    vol = (pl.col("volume") / pl.col("_f")).round(0).cast(pl.Int64).alias("volume")
    return m.with_columns(*px, vol).drop("_d", "_f").sort("ts")


@dataclass(frozen=True, slots=True)
class InPlay:
    fit: LineFit  # the line traded (hour level for cascade variants)
    roots: tuple[str, ...]

    @property
    def root(self) -> str:
        return min(self.roots, key=ROOT_RANK.__getitem__)


def lines_in_play(
    sd: SymbolData,
    x: float,
    variant: Variant,
    params: CascadeParams,
    max_distance_atr: float,
) -> list[InPlay]:
    day = sd.frames["day"]
    nd = day.completed(x)
    hour = sd.frames["hour"]
    nh = hour.completed(x)
    if nd < 20 or nh < 1:
        return []
    last = hour.close[nh - 1]
    atr = day.log_atr(nd)
    if atr is None:
        return []
    roots = ("hour",) if variant == "hour_local" else HTF_LEVELS
    found: dict[tuple, InPlay] = {}
    for r in roots:
        until = r if variant == "unrefined" else "hour"
        fit = cascade(sd.states, x, r, "resistance", params, until=until)
        if fit is None or fit.inside_violations > params.max_inside_violations:
            continue
        if any(not f.live for f in fit.chain()):
            continue
        lv = fit.line.price(x)
        if lv <= last or math.log(lv / last) > max_distance_atr * atr:
            continue
        k = fit.line.key
        prev = found.get(k)
        # roots run from month down, so the first fit found keeps the longest chain
        found[k] = InPlay(prev.fit, prev.roots + (r,)) if prev else InPlay(fit, (r,))
    return list(found.values())


@dataclass(slots=True)
class Trade:
    symbol: str
    day: date
    variant: str
    root: str
    roots: str
    origins: str
    result: TradeResult
    features: dict[str, float | str]
    fit: LineFit | None = None


@dataclass(slots=True)
class Funnel:
    in_play: Counter = field(default_factory=Counter)
    broke: Counter = field(default_factory=Counter)
    retested: Counter = field(default_factory=Counter)
    confirmed: Counter = field(default_factory=Counter)


def run_symbol(
    sd: SymbolData,
    start: date,
    end: date,
    variant: Variant,
    cparams: CascadeParams,
    eparams: EntryParams,
    max_distance_atr: float = 1.0,
) -> tuple[list[Trade], Funnel]:
    m5, hour, day = sd.frames["m5"], sd.frames["hour"], sd.frames["day"]
    trades: list[Trade] = []
    funnel = Funnel()
    days = [d for d in sd.cal.days if start <= d <= end]
    for d in days:
        x0 = sd.cal.x(d)
        i0 = m5.completed(x0)
        i1 = m5.completed(x0 + 1.0)
        if i1 - i0 < 10:
            continue
        trackers: dict[tuple, tuple[QuestionTracker, InPlay]] = {}
        seen: set[tuple] = set()
        pos_until = -1
        for t in range(i0, i1):
            xs = m5.x_start[t]
            if t == i0 or abs((xs - x0) * SESSION_MINUTES % 60) < 1e-6:
                plays = lines_in_play(sd, xs, variant, cparams, max_distance_atr)
                keys = {p.fit.line.key for p in plays}
                for k in [k for k, (tr, _) in trackers.items() if tr.stage == "break"]:
                    if k not in keys:
                        del trackers[k]
                for p in plays:
                    k = p.fit.line.key
                    if k in trackers:
                        continue
                    if k not in seen:
                        seen.add(k)
                        funnel.in_play[p.root] += 1
                    trackers[k] = (QuestionTracker(eparams, p.fit.line.price), p)
            hits = []
            for k, (tr, p) in trackers.items():
                before = tr.stage
                e = tr.step(m5, t, hour)
                if before == "break" and tr.stage != "break":
                    funnel.broke[p.root] += 1
                if tr.retest_index == t:
                    funnel.retested[p.root] += 1
                if e is not None:
                    funnel.confirmed[p.root] += 1
                    hits.append((ROOT_RANK[p.root], e, p))
            if hits and t > pos_until:
                hits.sort(key=lambda h: h[0])
                _, e, p = hits[0]
                res = simulate_exit(m5, e, p.fit.line.price, eparams)
                pos_until = res.exit_index
                trades.append(_trade(sd, d, variant, p, res, day, hour))
    return trades, funnel


def _trade(
    sd: SymbolData, d: date, variant: str, p: InPlay, res: TradeResult, day: TFBars, hour: TFBars
) -> Trade:
    m5 = sd.frames["m5"]
    x = m5.x_start[res.entry.break_index]
    chain = p.fit.chain()
    feats: dict[str, float | str] = {}
    for lv in HTF_LEVELS:
        st = sd.states[lv]
        feats[f"structure_{lv}"] = structure(st, st.tf.completed(x))
    for f in chain:
        feats[f"touches_{f.level}"] = f.touches
    nd = day.completed(x)
    feats["daily_atr_pct"] = round(100 * (day.log_atr(nd) or float("nan")), 3)
    feats["slope_pct_per_session"] = round(100 * p.fit.line.slope, 3)
    feats["line_age_sessions"] = round(x - p.fit.line.x2, 2)
    feats["entry_minute"] = round((m5.x_end[res.entry.index] - math.floor(x)) * SESSION_MINUTES)
    feats["risk_pct"] = round(100 * (res.entry.price - res.entry.stop) / res.entry.price, 3)
    b = res.entry.break_index
    lo = max(b - 12, 0)
    base = [m5.volume[j] for j in range(lo, b)]
    feats["break_rvol"] = round(m5.volume[b] / (sum(base) / len(base)), 2) if base else 0.0
    origins = ">".join(f"{f.level[0].upper()}:{f.origin}" for f in chain)
    return Trade(sd.symbol, d, variant, p.root, "+".join(p.roots), origins, res, feats, p.fit)


def trades_frame(trades: list[Trade]) -> pl.DataFrame:
    rows = []
    for t in trades:
        r = t.result
        rows.append(
            {
                "symbol": t.symbol,
                "day": t.day,
                "variant": t.variant,
                "root": t.root,
                "roots": t.roots,
                "origins": t.origins,
                "entry_index": r.entry.index,
                "entry": r.entry.price,
                "stop": r.entry.stop,
                "target": r.entry.target,
                "exit": r.exit_price,
                "reason": r.reason,
                "r_gross": round(r.r_gross, 4),
                "r_net": round(r.r_net, 4),
                **{k: v for k, v in t.features.items()},
            }
        )
    return pl.DataFrame(rows, infer_schema_length=None)
