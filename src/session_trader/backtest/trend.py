"""Hourly and weekly swing structure for trend filters (signal-engine.md 7.6).

``TrendOracle`` answers "what was the hourly (or weekly) structure of this
symbol at time ``now``" from bars that had closed by ``now``: the paper's
Definition 3.1 on the last two confirmed swing highs and lows
(``mtf.lines.structure``), with the pivot settings of ``mtf.lines``. It is
built once from the local store (daily split-adjusted bars plus minute bars,
the same loading as the multi-timeframe study) and shared by every run of a
sweep. A symbol without daily bars reports ``unknown``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from session_trader.backtest.data import ET
from session_trader.signals.mtf.bars import OPEN_MINUTE, SESSION_MINUTES
from session_trader.signals.mtf.lines import CascadeParams, structure
from session_trader.signals.mtf.study import SymbolData, load_symbol

LEVELS = ("hour", "week")


class TrendOracle:
    def __init__(self, data: dict[str, SymbolData]):
        self.data = data

    @classmethod
    def load(cls, root: Path, symbols: list[str]) -> TrendOracle:
        params = CascadeParams()
        out = {}
        for s in symbols:
            sd = load_symbol(root, s, params)
            if sd is not None:
                out[s.upper()] = sd
        return cls(out)

    def structure(self, symbol: str, level: str, now: datetime) -> str:
        """``up``, ``down``, ``range`` or ``unknown`` from bars complete at ``now``."""
        sd = self.data.get(symbol.upper())
        if sd is None or level not in sd.states:
            return "unknown"
        et = now.astimezone(ET)
        minute = min(max(et.hour * 60 + et.minute - OPEN_MINUTE, 0), SESSION_MINUTES)
        try:
            x = sd.cal.x(et.date(), minute)
        except KeyError:
            return "unknown"
        st = sd.states[level]
        return structure(st, st.tf.completed(x + 1e-9))
