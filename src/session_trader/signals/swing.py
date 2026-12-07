"""Swing pivot detection with an explicit confirmation lag.

A swing low at bar ``i`` is a bar whose low is strictly below the ``k`` bars
before it and at or below the ``k`` bars after it. It cannot be known until
bar ``i + k`` has completed, so every pivot carries ``confirmed_at = i + k``
and callers may only use pivots with ``confirmed_at <= t`` when deciding at
bar ``t``. This is the look-ahead rule from docs/signal-engine.md section 3.1
applied to swing structure; docs/signal-engine.md section 7.5 describes it.

Ties: the left side is strict and the right side is not, so in a run of
equal lows only the first one becomes a pivot. Swing highs mirror this.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

PivotKind = Literal["high", "low"]


@dataclass(frozen=True, slots=True)
class Pivot:
    index: int  # bar where the extreme printed
    confirmed_at: int  # first bar at which the pivot is knowable (index + k)
    price: float
    kind: PivotKind


def find_pivots(highs: Sequence[float], lows: Sequence[float], k: int) -> list[Pivot]:
    """Return every swing high and low in the series, ordered by ``confirmed_at``.

    The result includes pivots confirmed at any bar; filter with
    ``confirmed_at <= t`` before using them at bar ``t``.
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    if len(highs) != len(lows):
        raise ValueError("highs and lows must have the same length")
    n = len(lows)
    out: list[Pivot] = []
    for i in range(k, n - k):
        out.extend(pivots_at(highs, lows, i, k))
    out.sort(key=lambda p: (p.confirmed_at, p.index, p.kind))
    return out


def pivots_at(highs: Sequence[float], lows: Sequence[float], i: int, k: int) -> list[Pivot]:
    """Pivots printed at bar ``i``, which needs bars ``i - k`` to ``i + k`` to exist.

    This is the incremental form of ``find_pivots``: a caller that has just
    completed bar ``t`` asks about ``i = t - k``. Returns an empty list when
    ``i`` is too close to either end of the data seen so far.
    """
    if i < k or i + k >= len(lows):
        return []
    out = []
    lo = lows[i]
    if lo < min(lows[i - k : i]) and lo <= min(lows[i + 1 : i + k + 1]):
        out.append(Pivot(i, i + k, float(lo), "low"))
    hi = highs[i]
    if hi > max(highs[i - k : i]) and hi >= max(highs[i + 1 : i + k + 1]):
        out.append(Pivot(i, i + k, float(hi), "high"))
    return out


def confirmed_by(pivots: Sequence[Pivot], t: int) -> list[Pivot]:
    """Pivots knowable at the close of bar ``t``."""
    return [p for p in pivots if p.confirmed_at <= t]
