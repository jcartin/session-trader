"""Trendlines in log price on session time, how well they fit, and the cascade.

A line runs through two confirmed swing pivots of the same kind (lows for
support, highs for resistance), in log price as Tori Trades' paper and
Bulkowski recommend, on the shared session-time axis of ``bars.py``. At one
timeframe a line is judged by:

touches
    Separate swings that came within ``tol`` of the line without closing
    through it. Consecutive touching bars count once.
inside violations
    Closes through the line between its two anchors. A line that price
    closed through while it was being formed is not a line (the paper's
    Remark 3.3: a clean line is an edge of the convex hull).
broken_at
    Session time of the first close through the line after its second
    anchor, if any. A line with no break is *live*.

The cascade (``cascade``) is the top-down process: find the best line on
the highest timeframe, then at each lower timeframe look for a line through
that timeframe's own pivots that stays inside a band around the parent line
(``band_atr`` times this timeframe's average true range) at both anchors and
at the decision time. The best such line replaces the parent; if none
exists, the parent line is carried down unchanged (``inherited``). The band
shrinks with the timeframe, so the line is pinned down more tightly at each
step. See docs/signal-engine.md section 7.7.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from session_trader.signals.mtf.bars import TFBars
from session_trader.signals.swing import Pivot, find_pivots

LineKind = Literal["support", "resistance"]
Origin = Literal["local", "refined", "inherited"]
Structure = Literal["up", "down", "range", "unknown"]

HTF_LEVELS = ("month", "week", "day", "hour")


class LevelParams(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    pivot_k: int = Field(ge=1, le=20)
    lookback_bars: int = Field(ge=10, le=5000)
    max_pivots: int = Field(12, ge=2, le=40)
    min_span_bars: int = Field(3, ge=1, le=500)
    tol_atr: float = Field(0.25, ge=0.0, le=3.0)
    band_atr: float = Field(1.0, ge=0.0, le=10.0)
    atr_window: int = Field(14, ge=2, le=100)


def _default_levels() -> dict[str, LevelParams]:
    return {
        "month": LevelParams(pivot_k=2, lookback_bars=72, min_span_bars=3),
        "week": LevelParams(pivot_k=3, lookback_bars=156, min_span_bars=4),
        "day": LevelParams(pivot_k=5, lookback_bars=250, min_span_bars=10),
        "hour": LevelParams(pivot_k=5, lookback_bars=420, min_span_bars=10),
    }


class CascadeParams(BaseModel, frozen=True):
    """Defaults are uncalibrated starting points."""

    model_config = ConfigDict(extra="forbid")

    levels: dict[str, LevelParams] = Field(default_factory=_default_levels)
    max_inside_violations: int = Field(0, ge=0, le=5)
    violation_penalty: float = Field(3.0, ge=0.0)
    span_weight: float = Field(0.5, ge=0.0)


@dataclass(frozen=True, slots=True)
class LogLine:
    kind: LineKind
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def slope(self) -> float:
        """Log price per session (about the fractional move per session)."""
        return (self.y2 - self.y1) / (self.x2 - self.x1)

    def y(self, x: float) -> float:
        return self.y2 + self.slope * (x - self.x2)

    def price(self, x: float) -> float:
        return math.exp(self.y(x))

    @property
    def key(self) -> tuple[str, float, float]:
        return (self.kind, round(self.x1, 4), round(self.x2, 4))


@dataclass(frozen=True, slots=True)
class LineFit:
    line: LogLine
    level: str
    origin: Origin
    touches: int
    inside_violations: int
    broken_at: float | None
    span_bars: int
    score: float
    tol: float  # log units
    band: float  # log units, 0 at the root
    parent: LineFit | None = None

    @property
    def live(self) -> bool:
        return self.broken_at is None

    def chain(self) -> list[LineFit]:
        out, f = [], self
        while f is not None:
            out.append(f)
            f = f.parent
        return out[::-1]


@dataclass(slots=True)
class LevelState:
    """Pivots for one timeframe, computed once over the whole series.

    Pivot detection at bar ``i`` reads bars up to ``i + k`` only, so filtering
    the full result by ``confirmed_at < n`` equals running on the first ``n``
    bars (the look-ahead tests check this).
    """

    tf: TFBars
    params: LevelParams
    pivots: list[Pivot] = field(default_factory=list)

    def __post_init__(self) -> None:
        if len(self.tf) > 2 * self.params.pivot_k:
            self.pivots = find_pivots(self.tf.high, self.tf.low, self.params.pivot_k)

    def known(self, n: int, kind: Literal["high", "low"]) -> list[Pivot]:
        lo = n - self.params.lookback_bars
        out = [p for p in self.pivots if p.confirmed_at < n and p.kind == kind and p.index >= lo]
        out.sort(key=lambda p: p.index)
        return out[-self.params.max_pivots :]

    def anchor(self, p: Pivot) -> tuple[float, float]:
        if p.kind == "low":
            return self.tf.x_low[p.index], math.log(p.price)
        return self.tf.x_high[p.index], math.log(p.price)


def structure(state: LevelState, n: int) -> Structure:
    """Paper Definition 3.1 on the last two confirmed highs and lows."""
    hs, ls = state.known(n, "high"), state.known(n, "low")
    if len(hs) < 2 or len(ls) < 2:
        return "unknown"
    hh, hl = hs[-1].price > hs[-2].price, ls[-1].price > ls[-2].price
    lh, ll = hs[-1].price < hs[-2].price, ls[-1].price < ls[-2].price
    if hh and hl:
        return "up"
    if lh and ll:
        return "down"
    return "range"


def evaluate(
    line: LogLine,
    tf: TFBars,
    n: int,
    tol: float,
    level: str,
    origin: Origin,
    params: CascadeParams,
    band: float = 0.0,
    parent: LineFit | None = None,
) -> LineFit:
    """Fit statistics of ``line`` on the first ``n`` bars of ``tf``."""
    support = line.kind == "support"
    touches = inside = 0
    broken_at: float | None = None
    prev_touch = False
    span = 0
    for j in range(n):
        if tf.x_end[j] < line.x1 - 1e-9:
            continue
        if tf.x_start[j] <= line.x2 + 1e-9:
            span += 1
        yc = math.log(tf.close[j])
        lc = line.y(tf.x_end[j])
        through = yc < lc - tol if support else yc > lc + tol
        if through:
            prev_touch = False
            if tf.x_end[j] <= line.x2 + 1e-9 or tf.x_start[j] <= line.x2 + 1e-9:
                inside += 1
                continue
            broken_at = tf.x_end[j]
            break
        if support:
            gap = math.log(tf.low[j]) - line.y(tf.x_low[j])
        else:
            gap = line.y(tf.x_high[j]) - math.log(tf.high[j])
        touch = gap <= tol
        if touch and not prev_touch:
            touches += 1
        prev_touch = touch
    score = (
        touches
        - params.violation_penalty * inside
        + params.span_weight * math.log1p(max(span - 1, 0))
    )
    return LineFit(line, level, origin, touches, inside, broken_at, span, score, tol, band, parent)


def _pairs(state: LevelState, n: int, kind: LineKind) -> list[LogLine]:
    pk: Literal["high", "low"] = "low" if kind == "support" else "high"
    piv = state.known(n, pk)
    out = []
    for a in range(len(piv)):
        for b in range(a + 1, len(piv)):
            if piv[b].index - piv[a].index < state.params.min_span_bars:
                continue
            x1, y1 = state.anchor(piv[a])
            x2, y2 = state.anchor(piv[b])
            if x2 - x1 <= 1e-9:
                continue
            out.append(LogLine(kind, x1, y1, x2, y2))
    return out


def _rank(f: LineFit) -> tuple[bool, float]:
    return (f.live, f.score)


def best_local(
    state: LevelState, n: int, kind: LineKind, params: CascadeParams
) -> LineFit | None:
    """Best line through this timeframe's own pivots, live lines first."""
    atr = state.tf.log_atr(n, state.params.atr_window)
    if atr is None:
        return None
    tol = state.params.tol_atr * atr
    best: LineFit | None = None
    for line in _pairs(state, n, kind):
        f = evaluate(line, state.tf, n, tol, state.tf.level, "local", params)
        if f.inside_violations > params.max_inside_violations:
            continue
        if best is None or _rank(f) > _rank(best):
            best = f
    return best


def refine(
    parent: LineFit, state: LevelState, n: int, x_now: float, params: CascadeParams
) -> LineFit | None:
    """Re-draw ``parent`` with this timeframe's pivots inside its band.

    Returns the parent line re-scored at this timeframe (``inherited``) when
    no child line fits; its ``inside_violations`` then says whether it still
    holds at this resolution. None when this timeframe has too little data.
    """
    atr = state.tf.log_atr(n, state.params.atr_window)
    if atr is None:
        return None
    tol = state.params.tol_atr * atr
    band = state.params.band_atr * atr
    p = parent.line
    level = state.tf.level
    inherited = evaluate(p, state.tf, n, tol, level, "inherited", params, band, parent)
    best: LineFit | None = inherited
    if inherited.inside_violations > params.max_inside_violations:
        best = None  # the parent does not survive a closer look; a child may
    for line in _pairs(state, n, p.kind):
        if (
            abs(line.y1 - p.y(line.x1)) > band
            or abs(line.y2 - p.y(line.x2)) > band
            or abs(line.y(x_now) - p.y(x_now)) > band
        ):
            continue
        f = evaluate(line, state.tf, n, tol, level, "refined", params, band, parent)
        if f.inside_violations > params.max_inside_violations:
            continue
        if best is None or _rank(f) > _rank(best):
            best = f
    return best or inherited


def cascade(
    states: dict[str, LevelState],
    x_now: float,
    root: str,
    kind: LineKind,
    params: CascadeParams,
    until: str = "hour",
) -> LineFit | None:
    """Top-down line from ``root`` refined at each lower level down to ``until``.

    Uses only bars complete at ``x_now``. Returns the finest fit (walk
    ``.chain()`` for the whole path), or None if the root has no line.
    """
    order = [lv for lv in HTF_LEVELS if lv in states]
    i0, i1 = order.index(root), order.index(until)
    st = states[root]
    fit = best_local(st, st.tf.completed(x_now), kind, params)
    if fit is None:
        return None
    for lv in order[i0 + 1 : i1 + 1]:
        st = states[lv]
        child = refine(fit, st, st.tf.completed(x_now), x_now, params)
        if child is None:
            return fit
        fit = child
    return fit
