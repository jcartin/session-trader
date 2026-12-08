"""Multi-timeframe trendline cascade and the three entry questions (signal-engine.md 7.7)."""

import math
from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest

from session_trader.signals.mtf.bars import (
    Calendar,
    TFBars,
    aggregate,
    daily_bars,
    extreme_minutes,
    intraday_bars,
    prefix,
)
from session_trader.signals.mtf.entry import EntryParams, QuestionTracker, simulate_exit
from session_trader.signals.mtf.lines import (
    CascadeParams,
    LevelParams,
    LevelState,
    LogLine,
    cascade,
    evaluate,
    refine,
    structure,
)

P = CascadeParams()


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def tf_from(level: str, rows: list[tuple[float, float, float]], x0: float = 0.0, w: float = 1.0):
    """Bars of width ``w`` sessions from (high, low, close); open = previous close."""
    tf = TFBars(level, [], [], [], [], [], [], [], [], [], [])
    prev = rows[0][2]
    for i, (h, lo, c) in enumerate(rows):
        xs = x0 + i * w
        tf.start.append(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=i))
        tf.x_start.append(xs)
        tf.x_end.append(xs + w)
        tf.x_high.append(xs + w / 2)
        tf.x_low.append(xs + w / 2)
        tf.open.append(prev)
        tf.high.append(h)
        tf.low.append(lo)
        tf.close.append(c)
        tf.volume.append(1000.0)
        prev = c
    return tf


# --- bars -------------------------------------------------------------------


def minute_frame(days: list[date], price) -> pl.DataFrame:
    rows = []
    for di, d in enumerate(days):
        t0 = datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC)  # 09:30 ET in winter
        for m in range(390):
            p = price(di, m)
            rows.append((t0 + timedelta(minutes=m), p, p + 0.01, p - 0.01, p, 100))
    return pl.DataFrame(
        rows, schema=["ts", "open", "high", "low", "close", "volume"], orient="row"
    ).with_columns(pl.col("ts").dt.replace_time_zone("UTC"))


def test_calendar_and_intraday_buckets():
    days = weekdays(date(2026, 1, 5), 2)
    cal = Calendar(tuple(days))
    assert cal.x(days[1], 195) == pytest.approx(1.5)
    mf = minute_frame(days, lambda di, m: 2.0 + (0.5 if (di, m) == (1, 100) else 0.0))
    hour = intraday_bars(mf, cal, 60, "hour")
    assert len(hour) == 14  # 7 per session, the last one 30 minutes
    assert hour.x_end[6] == pytest.approx(1.0)
    assert hour.x_end[5] - hour.x_start[5] == pytest.approx(60 / 390)
    j = 7 + 1  # session 2, 10:30 to 11:30
    assert hour.high[j] == pytest.approx(2.51)
    assert hour.x_high[j] == pytest.approx(1 + 100.5 / 390)
    assert hour.completed(1 + 120 / 390) == 9


def test_aggregate_keeps_where_the_extreme_printed():
    days = weekdays(date(2026, 1, 5), 15)  # three full weeks
    cal = Calendar(tuple(days))
    lows = [5.0] * 15
    lows[7] = 4.0  # Wednesday of week 2
    daily = pl.DataFrame(
        {
            "ts": [datetime(d.year, d.month, d.day, 5, tzinfo=UTC) for d in days],
            "open": [5.5] * 15,
            "high": [6.0] * 15,
            "low": lows,
            "close": [5.5] * 15,
            "volume": [1] * 15,
        }
    )
    mf = minute_frame([days[7]], lambda di, m: 5.0 - (1.0 if m == 42 else 0.0))
    day = daily_bars(daily, cal, extreme_minutes(mf))
    week = aggregate(day, cal, "week")
    assert len(week) == 3
    assert week.low[1] == 4.0
    assert week.x_low[1] == pytest.approx(7 + 42.5 / 390)  # the day and minute of the low
    assert week.x_end[1] == pytest.approx(10.0)
    month = aggregate(day, cal, "month")
    assert len(month) == 1 and month.low[0] == 4.0


# --- lines ------------------------------------------------------------------


def test_evaluate_counts_touches_violations_and_break():
    # support at 10.0 (flat); touches at bars 2, 5, 8; a close below at bar 11
    rows = [(10.6, 10.2, 10.4)] * 12
    for i in (2, 5, 8):
        rows[i] = (10.5, 10.0, 10.3)
    rows[11] = (10.2, 9.6, 9.7)
    tf = tf_from("day", rows)
    line = LogLine("support", 2.5, math.log(10.0), 5.5, math.log(10.0))
    f = evaluate(line, tf, len(tf), 0.002, "day", "local", P)
    assert f.touches == 3
    assert f.inside_violations == 0
    assert f.broken_at == pytest.approx(12.0)
    assert not f.live
    f9 = evaluate(line, tf, 10, 0.002, "day", "local", P)
    assert f9.live and f9.touches == 3


def test_evaluate_inside_violation():
    rows = [(10.6, 10.2, 10.4)] * 8
    rows[1] = (10.5, 10.0, 10.3)
    rows[3] = (10.2, 9.5, 9.6)  # closes under the line between the anchors
    rows[5] = (10.5, 10.0, 10.3)
    tf = tf_from("day", rows)
    line = LogLine("support", 1.5, math.log(10.0), 5.5, math.log(10.0))
    assert evaluate(line, tf, len(tf), 0.002, "day", "local", P).inside_violations == 1


def zigzag(n: int, lows_at: dict[int, float], base: float, close_off: float = 0.4):
    rows = []
    for i in range(n):
        lo = lows_at.get(i, base)
        rows.append((lo + 0.6, lo, lo + (close_off if i in lows_at else 0.4)))
    return tf_from("x", rows)


def test_refine_moves_the_line_to_child_pivots_inside_the_band():
    # parent: support through (0, 10) and (40, 10.4) on a coarse level
    parent_tf = zigzag(50, {5: 10.0, 25: 10.2, 45: 10.4}, 11.0)
    parent_tf.level = "week"
    lp = LevelParams(pivot_k=2, lookback_bars=100, min_span_bars=3)
    params = CascadeParams(levels={"week": lp, "day": lp})
    ps = LevelState(parent_tf, lp)
    root = cascade({"week": ps}, 50.0, "week", "support", params, until="week")
    assert root is not None and root.origin == "local"
    # child: lows about 4% under the parent line (inside the band) and closes
    # under it, so the parent fails at this resolution and a child line wins
    child_tf = zigzag(50, {5: 9.6, 15: 9.7, 25: 9.8, 35: 9.9, 45: 10.0}, 10.6, close_off=0.05)
    child_tf.level = "day"
    cs = LevelState(child_tf, lp)
    child = refine(root, cs, 50, 50.0, params)
    assert child is not None and child.origin == "refined"
    assert child.touches >= 4
    assert child.parent is root
    assert [f.level for f in child.chain()] == ["week", "day"]


def test_refine_inherits_when_no_child_pivot_is_near():
    lp = LevelParams(pivot_k=2, lookback_bars=100, min_span_bars=3, band_atr=0.1)
    params = CascadeParams(levels={"week": lp, "day": lp})
    parent_tf = zigzag(50, {5: 10.0, 25: 10.2, 45: 10.4}, 11.0)
    parent_tf.level = "week"
    root = cascade({"week": LevelState(parent_tf, lp)}, 50.0, "week", "support", params, "week")
    child_tf = zigzag(50, {10: 12.0, 30: 12.5}, 13.0)  # far above the parent line
    child_tf.level = "day"
    child = refine(root, LevelState(child_tf, lp), 50, 50.0, params)
    assert child is not None and child.origin == "inherited"
    assert child.line == root.line


def test_cascade_has_no_look_ahead():
    import random

    rnd = random.Random(7)
    p, rows = 5.0, []
    for _ in range(400):
        p *= math.exp(rnd.gauss(0, 0.02))
        rows.append((p * 1.01, p * 0.99, p))
    day = tf_from("day", rows)
    days = weekdays(date(2025, 1, 6), 400)
    cal = Calendar(tuple(days))
    frames = {
        "month": aggregate(day, cal, "month"),
        "week": aggregate(day, cal, "week"),
        "day": day,
    }
    params = CascadeParams()
    x = 300.0
    full = {k: LevelState(v, params.levels[k]) for k, v in frames.items()}
    cut = {
        k: LevelState(prefix(v, v.completed(x)), params.levels[k]) for k, v in frames.items()
    }
    for kind in ("support", "resistance"):
        for r in ("month", "week", "day"):
            a = cascade(full, x, r, kind, params, until="day")
            b = cascade(cut, x, r, kind, params, until="day")
            assert (a is None) == (b is None)
            if a is not None:
                assert a.line == b.line and a.touches == b.touches
                assert a.broken_at == b.broken_at
    assert structure(full["day"], 300) == structure(cut["day"], 300)


# --- the three questions ----------------------------------------------------

M5 = 5 / 390


def m5_bars(rows):
    return tf_from("m5", rows, 0.0, M5)


FLAT = LogLine("resistance", -1.0, math.log(10.0), -0.5, math.log(10.0))
LINE = FLAT.price  # 10.00 everywhere


def drive(rows, params=None):
    bars = m5_bars(rows)
    tr = QuestionTracker(params or EntryParams(), LINE)
    for t in range(len(bars)):
        e = tr.step(bars, t)
        if e is not None:
            return tr, e, bars
    return tr, None, bars


BASE = [(9.95, 9.85, 9.9)] * 3


def test_break_retest_close_gives_an_entry():
    rows = BASE + [
        (10.12, 9.95, 10.10),  # 1: closes 1% over the line, top of range
        (10.11, 10.01, 10.04),  # 2: low back within 0.3% of the line
        (10.15, 10.03, 10.14),  # 3: closes above the retest high
    ]
    tr, e, _ = drive(rows)
    assert e is not None
    assert [m for _, m in tr.marks] == ["break", "retest", "entry"]
    assert e.index == 5 and e.price == 10.14
    assert e.stop == pytest.approx(9.98)  # retest low 10.01 less 0.2%, rounded down a tick
    assert e.target == pytest.approx(10.14 + 2 * (10.14 - 9.98))


def test_wick_through_is_not_a_break():
    rows = BASE + [(10.2, 9.9, 9.98), (10.0, 9.9, 9.95)]
    tr, e, _ = drive(rows)
    assert e is None and tr.stage == "break" and not tr.marks


def test_close_back_under_the_line_fails_the_setup():
    rows = BASE + [(10.12, 9.95, 10.10), (10.10, 9.80, 9.85)]
    tr, e, _ = drive(rows)
    assert e is None and [m for _, m in tr.marks] == ["break", "fail"]


def test_no_retest_in_time():
    rows = BASE + [(10.12, 9.95, 10.10)] + [(10.4, 10.2, 10.3)] * 13
    tr, e, _ = drive(rows)
    assert e is None and tr.marks[-1][1] == "no_retest"


def test_rejection_confirm_enters_on_the_retest_bar():
    rows = BASE + [(10.12, 9.95, 10.10), (10.08, 10.00, 10.07)]
    _, e, _ = drive(rows, EntryParams(confirm="rejection"))
    assert e is not None and e.index == 4


def test_exit_stop_and_target():
    rows = BASE + [(10.12, 9.95, 10.10), (10.11, 10.01, 10.04), (10.15, 10.03, 10.14)]
    p = EntryParams()
    _, e, _ = drive(rows + [(10.2, 9.9, 9.95)])
    bars = m5_bars(rows + [(10.2, 9.9, 9.95)])
    r = simulate_exit(bars, e, LINE, p)
    assert r.reason == "stop" and r.r_gross == pytest.approx(-1.0)
    bars = m5_bars(rows + [(10.70, 10.12, 10.6)])
    r = simulate_exit(bars, e, LINE, p)
    assert r.reason == "target" and r.r_gross == pytest.approx(2.0)
    assert r.r_net < r.r_gross


# --- data alignment ---------------------------------------------------------


def test_align_to_daily_rescales_only_pre_split_sessions():
    from session_trader.signals.mtf.study import align_to_daily

    days = weekdays(date(2026, 1, 5), 2)
    # raw minute prices: 0.20 before a 1:50 reverse split, 10.0 after
    mf = minute_frame(days, lambda di, m: 0.20 if di == 0 else 10.0)
    daily = pl.DataFrame(
        {
            "ts": [datetime(d.year, d.month, d.day, 5, tzinfo=UTC) for d in days],
            "close": [10.0, 10.0],  # split-adjusted
        }
    )
    out = align_to_daily(mf, daily)
    first = out.filter(pl.col("ts") < datetime(2026, 1, 6, tzinfo=UTC))
    second = out.filter(pl.col("ts") >= datetime(2026, 1, 6, tzinfo=UTC))
    assert first["close"].to_list()[0] == pytest.approx(10.0)
    assert first["volume"].to_list()[0] == 2  # 100 shares / 50
    assert second["close"].to_list()[0] == pytest.approx(10.0)
    assert second["volume"].to_list()[0] == 100
