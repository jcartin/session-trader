"""``breakout_retest``: long after a falling trendline breaks, is retested and holds.

A causal walk over completed bars for one symbol and one session, like
``swing_trendline``: it emits signal marks, not fills. The backtester's
adapter drives the same ``RetestTracker`` and ``exit_decision`` so the two
cannot drift apart. See docs/signal-engine.md section 7.6.

Rules, at the close of bar ``t``, using only pivots confirmed by ``t``:

Line
  The resistance line through the last two confirmed swing highs when the
  second is lower (``trendline.resistance_line``), spanning at least
  ``min_line_bars`` bars. With ``min_touches = 3`` an earlier confirmed swing
  high must also lie within ``touch_tol_pct`` of the line. A line gets one
  attempt: once it breaks it is never traded again, whatever happens next.

Break
  The first close above the line: ``close[t-1] <= line(t-1)``,
  ``close[t] >= line(t) * (1 + break_pct)``, and the close sits in the top
  ``1 - break_close_pos`` of the bar's range, and (if ``min_break_rvol > 0``)
  the bar's volume at least ``min_break_rvol`` times the mean of the
  ``rvol_window`` bars before it in the session. The line is frozen at the break.

Retest (within ``retest_bars`` bars after the break)
  A bar whose low comes within ``retest_tol_pct`` of the frozen line (or
  through it). The retest low is the lowest low from that bar until entry.
  The setup fails if any close is below ``line * (1 - fail_tol_pct)``, or if
  no retest comes in time, or no confirmation within ``confirm_bars`` of it.

Confirmation (``confirm``)
  - ``rejection``: the retest bar itself closes above the line, in the top
    half of its range (a wick into the zone that is bought).
  - ``retest_high``: a later bar closes above the retest bar's high.
  - ``breakout_high``: a bar after the retest closes above the break bar's high.

Entry at the confirming close. Stop: retest low less ``stop_buffer_pct``,
moved further down if needed so the entry-to-stop distance is at least
``min_stop_ticks`` ticks and ``stop_atr_mult`` times the average true range
of the last ``atr_window`` bars; rounded down to the tick. Target: entry + ``target_r`` times the risk.

Exit (when long), checked in this order
  1. ``stop``: the bar trades at or below the stop (the trailed stop, if
     trailing is on).
  2. ``target``: with ``exit_fill = "close"``, the close is at or above the
     target; with ``exit_fill = "limit"``, a resting sell limit at the target
     that fills when the bar trades through it.
  3. ``line_fail``: the close is below ``line * (1 - fail_tol_pct)``.
  4. ``end_of_data``: the last bar closes any open position.

Trailing stop (0.3.0, off when ``trail_trigger_r = 0``): once a completed
bar's high since entry reaches ``entry + trail_trigger_r * R``, the stop
rises to ``highest high - trail_r * R`` (rounded down to the tick) and never
falls (``trail_stop``).

Trend filters (0.3.0, applied by the backtest adapter at the confirming
close, from data that closed before it): ``hour_trend`` and ``week_trend``
require the hourly or weekly swing structure (Tori Trades' Definition 3.1,
``mtf.lines.structure``) to be in the listed state. ``any`` is off.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from session_trader.signals.swing import Pivot, find_pivots
from session_trader.signals.trendline import Trendline, resistance_line

NAME = "breakout_retest"
VERSION = "0.3.0"
TICK = 0.01

Confirm = Literal["rejection", "retest_high", "breakout_high"]
ExitReason = Literal["stop", "target", "line_fail", "end_of_data"]
ExitFill = Literal["close", "limit"]
TrendState = Literal["any", "up", "down", "not_up", "not_down"]


class BreakoutRetestParams(BaseModel, frozen=True):
    """Defaults are starting points, not calibrated values."""

    model_config = ConfigDict(extra="forbid")

    pivot_k: int = Field(3, ge=1, le=20)
    min_line_bars: int = Field(6, ge=1, le=390)
    min_touches: int = Field(2, ge=2, le=3)
    touch_tol_pct: float = Field(0.005, ge=0.0, le=0.05)
    break_pct: float = Field(0.002, ge=0.0, le=0.05)
    break_close_pos: float = Field(0.5, ge=0.0, le=1.0)
    retest_bars: int = Field(10, ge=1, le=60)
    retest_tol_pct: float = Field(0.003, ge=0.0, le=0.05)
    fail_tol_pct: float = Field(0.003, ge=0.0, le=0.05)
    confirm: Confirm = "retest_high"
    confirm_bars: int = Field(5, ge=1, le=30)
    stop_buffer_pct: float = Field(0.002, ge=0.0, le=0.05)
    target_r: float = Field(2.0, gt=0.0, le=10.0)
    # 0.2.0: floors on the stop distance and a breakout volume filter (0 = off)
    min_stop_ticks: int = Field(0, ge=0, le=100)
    stop_atr_mult: float = Field(0.0, ge=0.0, le=5.0)
    atr_window: int = Field(14, ge=2, le=100)
    min_break_rvol: float = Field(0.0, ge=0.0, le=10.0)
    rvol_window: int = Field(12, ge=2, le=100)
    bar_minutes: int = Field(5, ge=1, le=15)
    # 0.3.0: how the target is taken, a trailing stop (0 = off) and trend filters
    exit_fill: ExitFill = "close"
    trail_trigger_r: float = Field(0.0, ge=0.0, le=10.0)
    trail_r: float = Field(1.0, gt=0.0, le=10.0)
    hour_trend: TrendState = "any"
    week_trend: TrendState = "any"

    @field_validator("bar_minutes")
    @classmethod
    def _divides_session(cls, v: int) -> int:
        if 390 % v:
            raise ValueError("bar_minutes must divide the 390-minute session")
        return v

    def warmup_bars(self) -> int:
        return 2 * self.pivot_k + 1


def _round_down(price: float) -> float:
    return math.floor(price / TICK + 1e-9) * TICK


def line_key(line: Trendline) -> tuple[int, int]:
    return (line.p1.index, line.p2.index)


def qualifies(line: Trendline, known: Sequence[Pivot], p: BreakoutRetestParams) -> bool:
    """Span and touch requirements for a resistance line."""
    if line.p2.index - line.p1.index < p.min_line_bars:
        return False
    if p.min_touches <= 2:
        return True
    for q in known:
        if q.kind == "high" and q.index < line.p1.index:
            lv = line.value_at(q.index)
            if lv > 0 and abs(q.price - lv) / lv <= p.touch_tol_pct:
                return True
    return False


def average_true_range(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], t: int, window: int
) -> float | None:
    """Mean true range of the ``window`` bars ending at ``t`` (session only)."""
    if t - window < 0:
        return None
    trs = [
        max(highs[j], closes[j - 1]) - min(lows[j], closes[j - 1])
        for j in range(t - window + 1, t + 1)
    ]
    return sum(trs) / window


def relative_volume(volumes: Sequence[float], t: int, window: int) -> float | None:
    """Volume of bar ``t`` over the mean of the ``window`` bars before it."""
    if t - window < 0:
        return None
    base = sum(volumes[t - window : t]) / window
    return volumes[t] / base if base > 0 else None


def _close_pos(high: float, low: float, close: float) -> float:
    return 1.0 if high <= low else (close - low) / (high - low)


@dataclass(slots=True)
class Setup:
    line: Trendline
    break_index: int
    break_high: float
    retest_index: int | None = None
    retest_high: float | None = None
    retest_low: float | None = None


@dataclass(frozen=True, slots=True)
class Entry:
    index: int
    price: float
    stop: float
    target: float
    line: Trendline
    break_index: int
    retest_index: int
    retest_low: float


@dataclass(slots=True)
class RetestTracker:
    """Per-symbol, per-session state machine. Call ``step`` once per completed bar."""

    params: BreakoutRetestParams
    used: set[tuple[int, int]] = field(default_factory=set)
    setup: Setup | None = None

    def step(
        self,
        t: int,
        highs: Sequence[float],
        lows: Sequence[float],
        closes: Sequence[float],
        known: Sequence[Pivot],
        volumes: Sequence[float] | None = None,
    ) -> Entry | None:
        p = self.params
        if p.min_break_rvol > 0 and volumes is None:
            raise ValueError("min_break_rvol needs bar volumes")
        if t < p.warmup_bars() - 1:
            return None
        h, lo, c = highs[t], lows[t], closes[t]

        s = self.setup
        if s is not None:
            lv = s.line.value_at(t)
            if c < lv * (1 - p.fail_tol_pct) or lv <= 0:
                self.setup = None  # failed breakout
                return None
            if s.retest_index is None:
                if t - s.break_index > p.retest_bars:
                    self.setup = None
                    return None
                if lo <= lv * (1 + p.retest_tol_pct):
                    s.retest_index, s.retest_high, s.retest_low = t, h, lo
                    if p.confirm == "rejection" and c > lv and _close_pos(h, lo, c) >= 0.5:
                        return self._enter(t, highs, lows, closes)
                    if p.confirm == "rejection":
                        self.setup = None  # the retest bar is the only chance
                return None
            assert s.retest_low is not None and s.retest_high is not None
            if t - s.retest_index > p.confirm_bars:
                self.setup = None
                return None
            s.retest_low = min(s.retest_low, lo)
            trigger = s.retest_high if p.confirm == "retest_high" else s.break_high
            if c > trigger:
                return self._enter(t, highs, lows, closes)
            return None

        line = resistance_line(known)
        if line is None or line_key(line) in self.used or t < 1:
            return None
        if not qualifies(line, known, p):
            return None
        lv, prev = line.value_at(t), line.value_at(t - 1)
        if lv <= 0 or closes[t - 1] > prev:
            return None
        if c >= lv * (1 + p.break_pct) and _close_pos(h, lo, c) >= p.break_close_pos:
            if p.min_break_rvol > 0:
                assert volumes is not None
                rv = relative_volume(volumes, t, p.rvol_window)
                if rv is None or rv < p.min_break_rvol:
                    return None  # the line stays available for a later, stronger break
            self.used.add(line_key(line))
            self.setup = Setup(line, t, h)
        return None

    def _enter(
        self, t: int, highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]
    ) -> Entry | None:
        p = self.params
        s = self.setup
        self.setup = None
        assert s is not None and s.retest_index is not None and s.retest_low is not None
        close = closes[t]
        dist = close - s.retest_low * (1 - p.stop_buffer_pct)
        dist = max(dist, p.min_stop_ticks * TICK)
        if p.stop_atr_mult > 0:
            atr = average_true_range(highs, lows, closes, t, p.atr_window)
            if atr is None:
                return None
            dist = max(dist, p.stop_atr_mult * atr)
        stop = _round_down(close - dist)
        if stop >= close or stop <= 0:
            return None
        target = close + p.target_r * (close - stop)
        return Entry(t, close, stop, target, s.line, s.break_index, s.retest_index, s.retest_low)


def trend_ok(state: str, wanted: TrendState) -> bool:
    """Whether a swing structure (``up``, ``down``, ``range``, ``unknown``) passes."""
    if wanted == "any":
        return True
    if wanted in ("up", "down"):
        return state == wanted
    return state != wanted.removeprefix("not_") and state != "unknown"


def trail_stop(
    entry: float, stop0: float, stop: float, highest: float, p: BreakoutRetestParams
) -> float:
    """The stop after trailing: ``stop0`` is the initial stop (it defines R),
    ``stop`` the current one and ``highest`` the highest completed high since entry."""
    risk = entry - stop0
    if p.trail_trigger_r <= 0 or risk <= 0 or highest < entry + p.trail_trigger_r * risk:
        return stop
    return max(stop, _round_down(highest - p.trail_r * risk))


def exit_decision(
    line: Trendline, target: float, close: float, t: int, p: BreakoutRetestParams
) -> ExitReason | None:
    """Rule-based exits at the close of bar ``t`` when long (the stop is separate).

    With ``exit_fill = "limit"`` the target is a resting order, not a decision here.
    """
    if p.exit_fill == "close" and close >= target:
        return "target"
    if close < line.value_at(t) * (1 - p.fail_tol_pct):
        return "line_fail"
    return None


@dataclass(frozen=True, slots=True)
class RetestEvent:
    index: int
    kind: Literal["break", "retest", "entry", "exit"]
    price: float
    reason: str
    stop: float | None = None
    target: float | None = None


@dataclass(frozen=True, slots=True)
class RetestTrade:
    entry: RetestEvent
    exit: RetestEvent

    @property
    def r_multiple(self) -> float | None:
        assert self.entry.stop is not None
        risk = self.entry.price - self.entry.stop
        return (self.exit.price - self.entry.price) / risk if risk > 0 else None


@dataclass(slots=True)
class RetestRun:
    params: BreakoutRetestParams
    n_bars: int
    pivots: list[Pivot]
    events: list[RetestEvent] = field(default_factory=list)

    @property
    def trades(self) -> list[RetestTrade]:
        entries = [e for e in self.events if e.kind == "entry"]
        exits = [e for e in self.events if e.kind == "exit"]
        return [RetestTrade(a, b) for a, b in zip(entries, exits, strict=False)]


def run(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    params: BreakoutRetestParams | None = None,
    volumes: Sequence[float] | None = None,
) -> RetestRun:
    """Walk the bars in order and emit break, retest, entry and exit marks.

    The tracker keeps stepping while a position is open (as it does in the
    backtester, where entries for a busy symbol are dropped), so the setups
    seen are the same in both.
    """
    p = params or BreakoutRetestParams()
    n = len(closes)
    if not (len(opens) == len(highs) == len(lows) == n):
        raise ValueError("open, high, low and close must have the same length")
    pivots = find_pivots(highs, lows, p.pivot_k)
    out = RetestRun(p, n, pivots)
    tracker = RetestTracker(p)
    known: list[Pivot] = []
    cursor = 0
    pos: Entry | None = None
    stop = highest = 0.0

    for t in range(n):
        while cursor < len(pivots) and pivots[cursor].confirmed_at <= t:
            known.append(pivots[cursor])
            cursor += 1

        exited = False
        if pos is not None:
            reason: ExitReason | None = None
            price = closes[t]
            if lows[t] <= stop:
                reason, price = "stop", min(opens[t], stop)
            elif p.exit_fill == "limit" and highs[t] >= pos.target:
                reason, price = "target", max(opens[t], pos.target)
            else:
                reason = exit_decision(pos.line, pos.target, closes[t], t, p)
                if reason is None and t == n - 1:
                    reason = "end_of_data"
            if reason is not None:
                out.events.append(RetestEvent(t, "exit", price, reason))
                pos, exited = None, True
            else:
                highest = max(highest, highs[t])
                stop = trail_stop(pos.price, pos.stop, stop, highest, p)

        before = tracker.setup
        retested = before.retest_index if before else None
        entry = tracker.step(t, highs, lows, closes, known, volumes)
        s = tracker.setup
        if s is not None and s is not before:
            out.events.append(RetestEvent(t, "break", closes[t], "break"))
        if (s is not None and s.retest_index == t and retested is None) or (
            entry is not None and entry.retest_index == t
        ):
            out.events.append(RetestEvent(t, "retest", lows[t], "retest"))
        if entry is not None and pos is None and not exited and t < n - 1:
            pos, stop, highest = entry, entry.stop, entry.price
            out.events.append(
                RetestEvent(t, "entry", entry.price, p.confirm, entry.stop, entry.target)
            )
    return out
