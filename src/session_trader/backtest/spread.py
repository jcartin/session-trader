"""Spread model and synthetic quotes (docs/backtester.md section 4).

Minute bars carry no spread, so quotes are synthesized around a bar price:
``bid = price * (1 - s/2)`` rounded down to the tick and
``ask = price * (1 + s/2)`` rounded up, at least one tick apart. ``s`` comes
from, in order of preference:

1. stored NBBO snapshots: not yet stored (slice B),
2. ``symbol``: a measured median spread for the symbol (phase 0 Q3 or later
   NBBO history), in ``SpreadConfig.symbol_spread_pct``,
3. ``prior``: 1.5 percent below $3, 1.0 percent from $3 to $5.

Either source is widened by ``edge_widen`` (default 1.5, so 50 percent) in the
first and last ``edge_minutes`` of the session. Every fill records its source.
"""

from __future__ import annotations

import math
from datetime import time

from session_trader.backtest.config import SpreadConfig

OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60


def round_down(price: float, tick: float) -> float:
    return round(math.floor(price / tick + 1e-9) * tick, 10)


def round_up(price: float, tick: float) -> float:
    return round(math.ceil(price / tick - 1e-9) * tick, 10)


class SpreadModel:
    def __init__(self, cfg: SpreadConfig, tick: float = 0.01):
        self.cfg = cfg
        self.tick = tick
        self._symbol = {k.upper(): v for k, v in cfg.symbol_spread_pct.items()}

    def spread_frac(self, symbol: str, price: float, et: time) -> tuple[float, str]:
        """Full spread as a fraction of mid, and the source that priced it."""
        pct = self._symbol.get(symbol.upper())
        source = "symbol"
        if pct is None:
            source = "prior"
            pct = self.cfg.prior_below_3_pct if price < 3.0 else self.cfg.prior_3_to_5_pct
        m = et.hour * 60 + et.minute
        if m < OPEN_MIN + self.cfg.edge_minutes or m >= CLOSE_MIN - self.cfg.edge_minutes:
            pct *= self.cfg.edge_widen
        return pct / 100.0, source

    def quote(self, symbol: str, price: float, et: time) -> tuple[float, float, str]:
        """Synthetic (bid, ask, source) around ``price``."""
        s, source = self.spread_frac(symbol, price, et)
        bid = round_down(price * (1 - s / 2), self.tick)
        ask = round_up(price * (1 + s / 2), self.tick)
        if ask - bid < self.tick - 1e-9:
            ask = round(bid + self.tick, 10)
        return bid, ask, source
