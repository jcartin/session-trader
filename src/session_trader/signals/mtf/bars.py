"""Bars at several timeframes on one shared time axis.

Every timeframe is placed on *session time*: ``x = session_index + f`` where
``session_index`` counts trading sessions in the calendar and ``f`` is the
fraction of the 390-minute regular session that has elapsed (0 at 09:30 ET,
1 at 16:00). A line drawn through two monthly lows and the same line drawn on
hourly bars are then the same line, and its slope means the same thing at
every level: log price per session. This is what lets a higher timeframe's
line be projected onto a lower one and refined there.

Each bar records where on that axis its high and its low printed (``x_high``,
``x_low``). For a monthly bar that is the session (and, when minute data
exists, the minute) of the month's extreme, so a monthly pivot anchors a line
at the day it actually happened rather than at the middle of the month. This
"anchor snapping" is the first refinement step.

A bar is complete at ``x_end``; at decision time ``x`` only bars with
``x_end <= x`` may be used (docs/signal-engine.md section 3.1).
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

import polars as pl

ET = ZoneInfo("America/New_York")
SESSION_MINUTES = 390
OPEN_MINUTE = 9 * 60 + 30

LEVELS = ("month", "week", "day", "hour", "m5")


@dataclass(frozen=True, slots=True)
class Calendar:
    """Trading sessions in order; ``x`` maps a session and minute to session time."""

    days: tuple[date, ...]

    def index(self, d: date) -> int:
        i = bisect_left(self.days, d)
        if i == len(self.days) or self.days[i] != d:
            raise KeyError(f"{d} is not a session in the calendar")
        return i

    def x(self, d: date, minute: float = 0.0) -> float:
        """Session time at ``minute`` minutes after 09:30 ET on session ``d``."""
        return self.index(d) + minute / SESSION_MINUTES

    def day_at(self, x: float) -> date:
        return self.days[min(max(math.floor(x), 0), len(self.days) - 1)]


@dataclass(slots=True)
class TFBars:
    """One symbol's bars at one timeframe, as parallel lists, ascending."""

    level: str
    start: list[datetime]  # bar open, UTC (first session's open for D/W/M)
    x_start: list[float]
    x_end: list[float]
    x_high: list[float]
    x_low: list[float]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    volume: list[float]

    def __len__(self) -> int:
        return len(self.close)

    def completed(self, x: float) -> int:
        """Number of bars complete at session time ``x`` (they are a prefix)."""
        lo, hi = 0, len(self.x_end)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.x_end[mid] <= x + 1e-9:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def log_atr(self, n: int, window: int = 14) -> float | None:
        """Mean log true range of the ``window`` bars ending before index ``n``."""
        if n < 2:
            return None
        lo = max(1, n - window)
        trs = [
            math.log(max(self.high[j], self.close[j - 1]) / min(self.low[j], self.close[j - 1]))
            for j in range(lo, n)
        ]
        return sum(trs) / len(trs) if trs else None


def calendar_from_daily(daily: pl.DataFrame) -> Calendar:
    days = daily.select(pl.col("ts").dt.convert_time_zone("America/New_York").dt.date())
    return Calendar(tuple(sorted(set(days.to_series().to_list()))))


def _et_minute(ts: datetime) -> tuple[date, int]:
    t = ts.astimezone(ET)
    return t.date(), t.hour * 60 + t.minute - OPEN_MINUTE


def intraday_bars(minute: pl.DataFrame, cal: Calendar, minutes: int, level: str) -> TFBars:
    """Regular-session bars of ``minutes`` minutes built from one-minute bars.

    Buckets start at 09:30 ET; the last hourly bar is 15:30 to 16:00. The
    extreme's position is the minute it printed. Sessions missing from the
    calendar are skipped.
    """
    out = TFBars(level, [], [], [], [], [], [], [], [], [], [])
    key: tuple[date, int] | None = None
    for ts, o, h, lo, c, v in minute.select(
        "ts", "open", "high", "low", "close", "volume"
    ).iter_rows():
        d, m = _et_minute(ts)
        if m < 0 or m >= SESSION_MINUTES or d not in cal.days:
            continue
        b = m // minutes
        x = cal.x(d, m + 0.5)
        if (d, b) != key:
            key = (d, b)
            out.start.append(ts)
            out.x_start.append(cal.x(d, b * minutes))
            out.x_end.append(cal.x(d, min((b + 1) * minutes, SESSION_MINUTES)))
            out.open.append(o)
            out.high.append(h)
            out.low.append(lo)
            out.close.append(c)
            out.volume.append(float(v))
            out.x_high.append(x)
            out.x_low.append(x)
            continue
        if h > out.high[-1]:
            out.high[-1], out.x_high[-1] = h, x
        if lo < out.low[-1]:
            out.low[-1], out.x_low[-1] = lo, x
        out.close[-1] = c
        out.volume[-1] += v
    return out


def daily_bars(
    daily: pl.DataFrame, cal: Calendar, extreme_minutes: dict[date, tuple[float, float]] | None = None
) -> TFBars:
    """One bar per session. ``extreme_minutes`` maps a session to the minutes of
    its high and low (from minute data); without it the extreme sits mid-session.
    """
    out = TFBars("day", [], [], [], [], [], [], [], [], [], [])
    em = extreme_minutes or {}
    for ts, o, h, lo, c, v in daily.sort("ts").select(
        "ts", "open", "high", "low", "close", "volume"
    ).iter_rows():
        d = ts.astimezone(ET).date()
        if d not in cal.days:
            continue
        x0 = cal.x(d)
        mh, ml = em.get(d, (SESSION_MINUTES / 2, SESSION_MINUTES / 2))
        out.start.append(ts)
        out.x_start.append(x0)
        out.x_end.append(x0 + 1.0)
        out.x_high.append(x0 + mh / SESSION_MINUTES)
        out.x_low.append(x0 + ml / SESSION_MINUTES)
        out.open.append(o)
        out.high.append(h)
        out.low.append(lo)
        out.close.append(c)
        out.volume.append(float(v))
    return out


def extreme_minutes(minute: pl.DataFrame) -> dict[date, tuple[float, float]]:
    """Per session, the minutes after the open at which the RTH high and low printed."""
    best: dict[date, list[float]] = {}
    for ts, h, lo in minute.select("ts", "high", "low").iter_rows():
        d, m = _et_minute(ts)
        if m < 0 or m >= SESSION_MINUTES:
            continue
        cur = best.get(d)
        if cur is None:
            best[d] = [h, m + 0.5, lo, m + 0.5]
            continue
        if h > cur[0]:
            cur[0], cur[1] = h, m + 0.5
        if lo < cur[2]:
            cur[2], cur[3] = lo, m + 0.5
    return {d: (v[1], v[3]) for d, v in best.items()}


def _week_key(d: date) -> tuple[int, int]:
    iso = d.isocalendar()
    return iso.year, iso.week


def _month_key(d: date) -> tuple[int, int]:
    return d.year, d.month


def aggregate(day: TFBars, cal: Calendar, level: str) -> TFBars:
    """Weekly or monthly bars from daily bars, keeping where each extreme printed."""
    keyf: Callable[[date], tuple[int, int]] = _week_key if level == "week" else _month_key
    out = TFBars(level, [], [], [], [], [], [], [], [], [], [])
    key = None
    for i in range(len(day)):
        d = cal.day_at(day.x_start[i])
        k = keyf(d)
        if k != key:
            key = k
            out.start.append(day.start[i])
            out.x_start.append(day.x_start[i])
            out.x_end.append(day.x_end[i])
            out.open.append(day.open[i])
            out.high.append(day.high[i])
            out.low.append(day.low[i])
            out.close.append(day.close[i])
            out.volume.append(day.volume[i])
            out.x_high.append(day.x_high[i])
            out.x_low.append(day.x_low[i])
            continue
        out.x_end[-1] = day.x_end[i]
        if day.high[i] > out.high[-1]:
            out.high[-1], out.x_high[-1] = day.high[i], day.x_high[i]
        if day.low[i] < out.low[-1]:
            out.low[-1], out.x_low[-1] = day.low[i], day.x_low[i]
        out.close[-1] = day.close[i]
        out.volume[-1] += day.volume[i]
    return out


def prefix(tf: TFBars, n: int) -> TFBars:
    """The first ``n`` bars (used by look-ahead tests)."""
    return TFBars(
        tf.level,
        *(getattr(tf, f)[:n] for f in (
            "start", "x_start", "x_end", "x_high", "x_low",
            "open", "high", "low", "close", "volume",
        )),
    )


def as_lists(tf: TFBars) -> tuple[Sequence[float], Sequence[float]]:
    return tf.high, tf.low
