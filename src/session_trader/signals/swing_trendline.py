"""``swing_trendline``: long on a rising higher-low trendline, exit on a close through it.

This module is a causal walk over completed bars for one symbol and one
session. It produces signal marks (where the strategy would enter and exit)
for charts and fixtures. It is not a backtest: there are no fills, spread,
fees, sizing or risk rules here. Those belong to the backtester and the risk
manager. See docs/signal-engine.md section 7.5.

Rules at the close of bar ``t``, using only pivots confirmed by ``t``:

Entry (when flat)
  - a support line exists (last two swing lows are higher lows),
  - it is not the line of the trade just exited,
  - close[t] is above the line, by at most ``max_entry_distance_pct``,
  - trend strength (slope over return volatility) is at least ``min_strength``.
  The protective stop is the line's second pivot low less ``stop_buffer_pct``,
  rounded down to the tick.

Exit (when long), checked in this order
  1. ``stop``: the bar trades at or below the stop.
  2. ``structure_break``: the latest swing lows are no longer higher lows.
  3. ``close_through``: close[t] is below the current support line.
  4. ``end_of_data``: the last bar closes any open position.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from session_trader.signals.swing import Pivot, find_pivots
from session_trader.signals.trendline import Trendline, support_line, trend_strength

NAME = "swing_trendline"
VERSION = "0.2.0"
TICK = 0.01

ExitReason = Literal["stop", "structure_break", "close_through", "end_of_data"]


class SwingTrendlineParams(BaseModel, frozen=True):
    """Defaults are starting points, not calibrated values."""

    model_config = ConfigDict(extra="forbid")

    pivot_k: int = Field(3, ge=1, le=20)
    vol_window: int = Field(30, ge=5, le=390)
    min_strength: float = Field(0.05, ge=0.0, le=5.0)
    max_entry_distance_pct: float = Field(0.02, gt=0.0, le=0.2)
    stop_buffer_pct: float = Field(0.003, ge=0.0, le=0.05)
    # Bar length the rules run on. ``run`` takes bars of that length as given;
    # the backtester's adapter builds them from completed 1-minute bars.
    bar_minutes: int = Field(1, ge=1, le=15)

    @field_validator("bar_minutes")
    @classmethod
    def _divides_session(cls, v: int) -> int:
        if 390 % v:
            raise ValueError("bar_minutes must divide the 390-minute session")
        return v


@dataclass(frozen=True, slots=True)
class SignalEvent:
    index: int
    kind: Literal["entry", "exit"]
    price: float
    reason: str
    line_value: float | None
    strength: float | None
    stop: float | None = None


@dataclass(frozen=True, slots=True)
class SignalTrade:
    entry: SignalEvent
    exit: SignalEvent

    @property
    def gross_return(self) -> float:
        return self.exit.price / self.entry.price - 1.0

    @property
    def r_multiple(self) -> float | None:
        """Gross P/L in units of the initial entry-to-stop distance."""
        assert self.entry.stop is not None
        risk = self.entry.price - self.entry.stop
        return (self.exit.price - self.entry.price) / risk if risk > 0 else None


@dataclass(slots=True)
class SignalRun:
    params: SwingTrendlineParams
    n_bars: int
    pivots: list[Pivot]
    lines: list[Trendline | None]  # support line in force at each bar
    strength: list[float | None]
    events: list[SignalEvent] = field(default_factory=list)

    @property
    def trades(self) -> list[SignalTrade]:
        entries = [e for e in self.events if e.kind == "entry"]
        exits = [e for e in self.events if e.kind == "exit"]
        return [SignalTrade(a, b) for a, b in zip(entries, exits, strict=False)]


def _round_down(price: float) -> float:
    return math.floor(price / TICK + 1e-9) * TICK


def line_key(line: Trendline) -> tuple[int, int]:
    """Identity of a support line within a session: its two pivot bars."""
    return (line.p1.index, line.p2.index)


def entry_decision(
    line: Trendline | None,
    strength: float | None,
    close: float,
    t: int,
    last_line_key: tuple[int, int] | None,
    p: SwingTrendlineParams,
) -> float | None:
    """Entry rule at the close of bar ``t`` when flat. Returns the stop, or None.

    Shared by ``run`` and the backtester's strategy adapter so the two cannot
    drift apart.
    """
    if line is None or strength is None:
        return None
    if line_key(line) == last_line_key:
        return None
    lv = line.value_at(t)
    if close <= lv or (close - lv) / lv > p.max_entry_distance_pct or strength < p.min_strength:
        return None
    stop = _round_down(line.p2.price * (1.0 - p.stop_buffer_pct))
    return stop if stop < close else None


def exit_decision(line: Trendline | None, close: float, t: int) -> ExitReason | None:
    """Rule-based exits at the close of bar ``t`` when long (the stop is separate)."""
    if line is None:
        return "structure_break"
    if close < line.value_at(t):
        return "close_through"
    return None


def run(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    params: SwingTrendlineParams | None = None,
) -> SignalRun:
    """Walk the bars in order and emit entry and exit marks."""
    p = params or SwingTrendlineParams()
    n = len(closes)
    if not (len(opens) == len(highs) == len(lows) == n):
        raise ValueError("open, high, low and close must have the same length")

    pivots = find_pivots(highs, lows, p.pivot_k)
    out = SignalRun(p, n, pivots, [], [])

    # Pivots arrive in confirmed_at order, so a cursor keeps this O(n).
    known: list[Pivot] = []
    cursor = 0
    position: SignalEvent | None = None
    last_line_key: tuple[int, int] | None = None

    for t in range(n):
        while cursor < len(pivots) and pivots[cursor].confirmed_at <= t:
            known.append(pivots[cursor])
            cursor += 1

        line = support_line(known)
        lv = line.value_at(t) if line else None
        s = trend_strength(line, closes, t, p.vol_window) if line else None
        out.lines.append(line)
        out.strength.append(s)

        if position is not None:
            stop = position.stop
            assert stop is not None
            reason: ExitReason | None = None
            price = closes[t]
            if lows[t] <= stop:
                reason, price = "stop", min(opens[t], stop)
            else:
                reason = exit_decision(line, closes[t], t)
                if reason is None and t == n - 1:
                    reason = "end_of_data"
            if reason is not None:
                out.events.append(SignalEvent(t, "exit", price, reason, lv, s))
                position = None
            continue

        if t == n - 1:
            continue
        stop = entry_decision(line, s, closes[t], t, last_line_key, p)
        if stop is None:
            continue
        assert line is not None
        key = line_key(line)
        position = SignalEvent(t, "entry", closes[t], "line_hold", lv, s, stop)
        out.events.append(position)
        last_line_key = key

    return out
