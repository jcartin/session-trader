"""Swing-structure trendlines and a volatility-scaled strength score.

A support line runs through the last two confirmed swing lows when the second
is higher than the first (higher lows). A resistance line runs through the
last two confirmed swing highs when the second is lower (lower highs). If the
most recent pair does not have that shape there is no line: the structure is
broken, which is itself information.

Strength is the line's slope expressed as a fractional return per bar,
divided by the standard deviation of one-bar log returns over a trailing
window. It is dimensionless, so a steep line on a wild stock and a gentle
line on a quiet one can be compared, unlike the angle on a chart, which
depends on axis scaling.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from session_trader.signals.swing import Pivot

LineKind = Literal["support", "resistance"]


@dataclass(frozen=True, slots=True)
class Trendline:
    kind: LineKind
    p1: Pivot
    p2: Pivot

    @property
    def slope(self) -> float:
        """Price change per bar."""
        return (self.p2.price - self.p1.price) / (self.p2.index - self.p1.index)

    def value_at(self, i: int) -> float:
        return self.p2.price + self.slope * (i - self.p2.index)


def _last_two(pivots: Sequence[Pivot], kind: str) -> tuple[Pivot, Pivot] | None:
    same = [p for p in pivots if p.kind == kind]
    if len(same) < 2:
        return None
    a, b = sorted(same[-2:], key=lambda p: p.index)
    return a, b


def support_line(pivots: Sequence[Pivot]) -> Trendline | None:
    """Line through the last two swing lows if they are higher lows, else None.

    ``pivots`` must already be restricted to those confirmed at the decision bar.
    """
    pair = _last_two(pivots, "low")
    if pair is None or pair[1].price <= pair[0].price:
        return None
    return Trendline("support", *pair)


def resistance_line(pivots: Sequence[Pivot]) -> Trendline | None:
    """Line through the last two swing highs if they are lower highs, else None."""
    pair = _last_two(pivots, "high")
    if pair is None or pair[1].price >= pair[0].price:
        return None
    return Trendline("resistance", *pair)


def return_volatility(closes: Sequence[float], t: int, window: int) -> float | None:
    """Sample std of one-bar log returns over the ``window`` returns ending at ``t``.

    Returns None if the window is not full or volatility is zero.
    """
    if window < 2 or t - window < 0:
        return None
    rets = [math.log(closes[j] / closes[j - 1]) for j in range(t - window + 1, t + 1)]
    mean = sum(rets) / window
    var = sum((r - mean) ** 2 for r in rets) / (window - 1)
    if var <= 0:
        return None
    return math.sqrt(var)


def trend_strength(line: Trendline, closes: Sequence[float], t: int, window: int) -> float | None:
    """Slope as a fraction of the line's value per bar, over return volatility.

    Positive for a rising line, negative for a falling one. None when the
    volatility window is not full or the line is at or below zero at ``t``.
    """
    sigma = return_volatility(closes, t, window)
    level = line.value_at(t)
    if sigma is None or level <= 0:
        return None
    return (line.slope / level) / sigma
