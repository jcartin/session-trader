"""Per-symbol measures for choosing which names to watch (a first cut).

All measures are computed on daily bars (plus the higher timeframes built
from them) over the ``window`` sessions that end before ``as_of``, so they
can be ranked before a session without hindsight:

``touch_hold_rate``
    Of the sessions that touched a live daily line (best support and best
    resistance, re-drawn every ``step`` sessions), the share that closed on
    the right side of it. High means the name respects its lines.
``retest_rate``
    Of the daily closes through a resistance line, the share that came back
    to the line within ``retest_sessions`` without closing back under it
    (Bulkowski's throwback, 59% in his sample per the paper).
``break_follow_atr``
    Median close ``follow_sessions`` after a daily resistance break, minus
    the break close, in daily ATRs.
``aligned_levels``
    How many of month, week and day are in an up structure (paper
    Definition 3.1) at ``as_of``.
``line_nearby_rate``
    Share of sessions with a live cascade resistance line (root day or
    higher) within one daily ATR above the close: how often the method has
    something to trade.
``daily_atr_pct``
    Mean daily true range over the last 14 sessions, percent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from statistics import median

from session_trader.signals.mtf.bars import Calendar, TFBars
from session_trader.signals.mtf.lines import (
    CascadeParams,
    LevelState,
    best_local,
    cascade,
    structure,
)


@dataclass(frozen=True, slots=True)
class Criteria:
    symbol: str
    as_of: date
    sessions: int
    touch_hold_rate: float | None
    touches: int
    retest_rate: float | None
    breaks: int
    break_follow_atr: float | None
    aligned_levels: int
    line_nearby_rate: float | None
    daily_atr_pct: float | None
    close: float


def measure(
    symbol: str,
    cal: Calendar,
    states: dict[str, LevelState],
    as_of: date,
    params: CascadeParams,
    window: int = 250,
    step: int = 5,
    retest_sessions: int = 5,
    follow_sessions: int = 10,
) -> Criteria | None:
    day: TFBars = states["day"].tf
    end = day.completed(cal.x(as_of))
    if end < 60:
        return None
    start = max(30, end - window)
    holds = touches = breaks = retests = nearby = sessions = 0
    follow: list[float] = []
    for s0 in range(start, end, step):
        x = day.x_end[s0 - 1]
        lines = [
            f
            for kind in ("support", "resistance")
            if (f := best_local(states["day"], s0, kind, params)) is not None and f.live
        ]
        for s in range(s0, min(s0 + step, end)):
            for f in lines:
                L, sup = f.line, f.line.kind == "support"
                lc = L.y(day.x_end[s])
                yc = math.log(day.close[s])
                through = yc < lc - f.tol if sup else yc > lc + f.tol
                gap = (
                    math.log(day.low[s]) - L.y(day.x_low[s])
                    if sup
                    else L.y(day.x_high[s]) - math.log(day.high[s])
                )
                if through or gap <= f.tol:
                    touches += 1
                    holds += not through
                if through and not sup:
                    breaks += 1
                    retests += _retested(day, f, s, end, retest_sessions)
                    atr = day.log_atr(s + 1)
                    if atr and s + follow_sessions < end:
                        move = math.log(day.close[s + follow_sessions] / day.close[s])
                        follow.append(move / atr)
        sessions += 1
        cas = [
            cascade(states, x, r, "resistance", params, until="day")
            for r in ("month", "week", "day")
        ]
        atr = day.log_atr(s0)
        c = day.close[s0 - 1]
        if atr and any(
            f is not None
            and f.live
            and 0 < math.log(f.line.price(x) / c) <= atr
            for f in cas
        ):
            nearby += 1
    x_end = day.x_end[end - 1]
    aligned = sum(
        structure(states[lv], states[lv].tf.completed(x_end)) == "up"
        for lv in ("month", "week", "day")
    )
    atr = day.log_atr(end)
    return Criteria(
        symbol=symbol,
        as_of=as_of,
        sessions=end - start,
        touch_hold_rate=round(holds / touches, 3) if touches else None,
        touches=touches,
        retest_rate=round(retests / breaks, 3) if breaks else None,
        breaks=breaks,
        break_follow_atr=round(median(follow), 2) if follow else None,
        aligned_levels=aligned,
        line_nearby_rate=round(nearby / sessions, 3) if sessions else None,
        daily_atr_pct=round(100 * atr, 2) if atr else None,
        close=day.close[end - 1],
    )


def _retested(day: TFBars, f, s: int, end: int, n: int) -> bool:
    L = f.line
    for j in range(s + 1, min(s + 1 + n, end)):
        if math.log(day.close[j]) < L.y(day.x_end[j]) - f.tol:
            return False
        if math.log(day.low[j]) - L.y(day.x_low[j]) <= f.tol:
            return True
    return False


def shuffled_daily(day: TFBars, seed: int) -> TFBars:
    """The same daily bars in a random order, as a no-structure baseline.

    Each bar is kept relative to the previous close (gap, high, low, close and
    where in the session the extremes printed) and the bars are shuffled, so
    volatility and bar shape survive but any trend or level memory does not.
    ``touch_hold_rate`` on this series is what a name scores by chance.
    """
    import random

    rnd = random.Random(seed)
    n = len(day)
    rel = [
        (
            day.open[i] / day.close[i - 1],
            day.high[i] / day.close[i - 1],
            day.low[i] / day.close[i - 1],
            day.close[i] / day.close[i - 1],
            day.x_high[i] - day.x_start[i],
            day.x_low[i] - day.x_start[i],
        )
        for i in range(1, n)
    ]
    rnd.shuffle(rel)
    out = TFBars(
        "day", list(day.start), list(day.x_start), list(day.x_end),
        [day.x_high[0]], [day.x_low[0]], [day.open[0]], [day.high[0]], [day.low[0]],
        [day.close[0]], list(day.volume),
    )
    c = day.close[0]
    for i, (o, h, lo, cc, xh, xl) in enumerate(rel, start=1):
        out.open.append(c * o)
        out.high.append(c * h)
        out.low.append(c * lo)
        out.x_high.append(day.x_start[i] + xh)
        out.x_low.append(day.x_start[i] + xl)
        c *= cc
        out.close.append(c)
    return out
