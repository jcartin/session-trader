"""The three entry questions against a given resistance line, on 5-minute bars.

Tori Trades asks three things before taking a trendline trade:

1. Has price broken the line?  A ``break_tf`` candle (5-minute or hourly)
   *closes* at least ``break_pct`` beyond the line, the previous close of that
   timeframe was not, and the close is in the upper part of the
   candle's range (the first close past the threshold). A wick through the line is not a break. The previous
   close may be the prior session's last, so a gap that holds above the line
   is a break at the first candle's close.
2. Has price pulled back and retested it?  Within ``retest_bars`` 5-minute
   bars after the break, a bar's low comes back within ``retest_tol_pct`` of
   the line (or through it) without a close more than ``fail_tol_pct``
   below it.
3. Has the candle closed?  A later 5-minute candle (within ``confirm_bars``
   of the retest) closes above the retest bar's high (``retest_high``), or the
   retest bar itself closes back above the line in the top half of its range
   (``rejection``). Nothing is decided on an open candle.

Long only (design.md section 1). The line is the hour-level end of a
cascade (``lines.cascade``) and is frozen when question 1 is answered.
Setups do not carry overnight. The tracker is causal: ``step`` at bar ``t``
reads bars up to ``t`` only.

The trade that follows is for research (``study``): entry at the confirming
close, stop under the retest low with a floor of ``min_stop_ticks``, a
resting target at ``target_r`` R, and exits on the stop, the target, a close
back under the line, or 15:55 ET.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from session_trader.signals.mtf.bars import SESSION_MINUTES, TFBars

TICK = 0.01
BreakTF = Literal["m5", "hour"]
Confirm = Literal["retest_high", "rejection"]
Stage = Literal["break", "retest", "confirm"]


class EntryParams(BaseModel, frozen=True):
    """Defaults are uncalibrated starting points."""

    model_config = ConfigDict(extra="forbid")

    break_tf: BreakTF = "m5"
    break_pct: float = Field(0.002, ge=0.0, le=0.05)
    break_close_pos: float = Field(0.5, ge=0.0, le=1.0)
    retest_bars: int = Field(12, ge=1, le=78)
    retest_tol_pct: float = Field(0.003, ge=0.0, le=0.05)
    fail_tol_pct: float = Field(0.003, ge=0.0, le=0.05)
    confirm: Confirm = "retest_high"
    confirm_bars: int = Field(6, ge=1, le=78)
    stop_buffer_pct: float = Field(0.002, ge=0.0, le=0.05)
    min_stop_ticks: int = Field(10, ge=0, le=100)
    target_r: float = Field(2.0, gt=0.0, le=10.0)
    last_entry_minute: int = Field(330, ge=0, le=SESSION_MINUTES)  # 15:00 ET
    flat_minute: int = Field(385, ge=0, le=SESSION_MINUTES)  # 15:55 ET
    cost_pct: float = Field(0.0047, ge=0.0, le=0.05)  # round trip, as a fraction of entry


def _close_pos(h: float, lo: float, c: float) -> float:
    return 1.0 if h <= lo else (c - lo) / (h - lo)


def _minute(x: float) -> float:
    """Minutes after 09:30 ET; a bar ending at 16:00 gives 390, not 0."""
    return round((x - math.floor(x - 1e-9)) * SESSION_MINUTES, 6)


@dataclass(frozen=True, slots=True)
class Entry:
    index: int
    price: float
    stop: float
    target: float
    break_index: int
    retest_index: int
    retest_low: float


@dataclass(slots=True)
class QuestionTracker:
    """State machine for one line over one session's 5-minute bars.

    ``line_at(x)`` is the line's price at session time ``x``. ``hour`` gives
    the hourly bars when ``break_tf == "hour"``.
    """

    params: EntryParams
    line_at: Callable[[float], float]
    stage: Stage = "break"
    break_index: int | None = None
    retest_index: int | None = None
    retest_high: float = 0.0
    retest_low: float = math.inf
    done: bool = False
    marks: list[tuple[int, str]] = field(default_factory=list)

    def _broke(self, bars: TFBars, t: int, hour: TFBars | None) -> bool:
        p = self.params
        if p.break_tf == "m5":
            if t < 1:
                return False
            c, h, lo, x = bars.close[t], bars.high[t], bars.low[t], bars.x_end[t]
            pc, px = bars.close[t - 1], bars.x_end[t - 1]
        else:
            assert hour is not None
            n = hour.completed(bars.x_end[t])
            if n < 2 or abs(hour.x_end[n - 1] - bars.x_end[t]) > 1e-9:
                return False  # only at the close of an hourly candle
            j = n - 1
            c, h, lo, x = hour.close[j], hour.high[j], hour.low[j], hour.x_end[j]
            pc, px = hour.close[j - 1], hour.x_end[j - 1]
        lv = self.line_at(x)
        return (
            pc < self.line_at(px) * (1 + p.break_pct)
            and c >= lv * (1 + p.break_pct)
            and _close_pos(h, lo, c) >= p.break_close_pos
        )

    def step(self, bars: TFBars, t: int, hour: TFBars | None = None) -> Entry | None:
        if self.done:
            return None
        p = self.params
        lv = self.line_at(bars.x_end[t])
        c, h, lo = bars.close[t], bars.high[t], bars.low[t]
        if self.stage == "break":
            if self._broke(bars, t, hour):
                self.stage, self.break_index = "retest", t
                self.marks.append((t, "break"))
            return None
        assert self.break_index is not None
        if c < lv * (1 - p.fail_tol_pct):
            self.done = True
            self.marks.append((t, "fail"))
            return None
        if self.stage == "retest":
            if t - self.break_index > p.retest_bars:
                self.done = True
                self.marks.append((t, "no_retest"))
                return None
            if t > self.break_index and lo <= self.line_at(bars.x_low[t]) * (1 + p.retest_tol_pct):
                self.stage, self.retest_index = "confirm", t
                self.retest_high, self.retest_low = h, lo
                self.marks.append((t, "retest"))
                if p.confirm == "rejection":
                    if c > lv and _close_pos(h, lo, c) >= 0.5:
                        return self._enter(bars, t)
                    self.done = True
                    self.marks.append((t, "no_confirm"))
            return None
        assert self.retest_index is not None
        if t - self.retest_index > p.confirm_bars:
            self.done = True
            self.marks.append((t, "no_confirm"))
            return None
        self.retest_low = min(self.retest_low, lo)
        if c > self.retest_high:
            return self._enter(bars, t)
        return None

    def _enter(self, bars: TFBars, t: int) -> Entry | None:
        p = self.params
        self.done = True
        if _minute(bars.x_end[t]) > p.last_entry_minute:
            self.marks.append((t, "too_late"))
            return None
        assert self.break_index is not None and self.retest_index is not None
        close = bars.close[t]
        dist = max(close - self.retest_low * (1 - p.stop_buffer_pct), p.min_stop_ticks * TICK)
        stop = math.floor((close - dist) / TICK + 1e-9) * TICK
        if stop <= 0 or stop >= close:
            return None
        self.marks.append((t, "entry"))
        target = close + p.target_r * (close - stop)
        return Entry(t, close, stop, target, self.break_index, self.retest_index, self.retest_low)


ExitReason = Literal["stop", "target", "line_fail", "session_end"]


@dataclass(frozen=True, slots=True)
class TradeResult:
    entry: Entry
    exit_index: int
    exit_price: float
    reason: ExitReason
    r_gross: float
    r_net: float


def simulate_exit(
    bars: TFBars, e: Entry, line_at: Callable[[float], float], p: EntryParams
) -> TradeResult:
    """Walk forward from the bar after entry within the same session.

    Stop first (fill at the worse of the open and the stop), then a resting
    target (fill at the target when the high clears it by a tick), then a
    close below the line, then the flat time.
    """
    day = math.floor(bars.x_start[e.index] + 1e-9)
    risk = e.price - e.stop
    reason: ExitReason = "session_end"
    j, px = e.index, bars.close[e.index]
    for j in range(e.index + 1, len(bars)):
        if math.floor(bars.x_start[j] + 1e-9) != day:
            j -= 1
            px = bars.close[j]
            break
        if bars.low[j] <= e.stop:
            reason, px = "stop", min(bars.open[j], e.stop)
            break
        if bars.high[j] >= e.target + TICK:
            reason, px = "target", max(bars.open[j], e.target)
            break
        if bars.close[j] < line_at(bars.x_end[j]) * (1 - p.fail_tol_pct):
            reason, px = "line_fail", bars.close[j]
            break
        px = bars.close[j]
        if _minute(bars.x_end[j]) >= p.flat_minute:
            break
    gross = (px - e.price) / risk
    net = gross - p.cost_pct * e.price / risk
    return TradeResult(e, j, px, reason, gross, net)
