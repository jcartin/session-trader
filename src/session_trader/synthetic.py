"""Synthetic minute bars for demos and tests. Never mistaken for market data:
every chart drawn from these says so in its title.
"""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import polars as pl

SESSION_OPEN_UTC = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)  # 09:30 ET


def regime_walk(
    seed: int = 7,
    n_bars: int = 390,
    start_price: float = 3.0,
    bar_vol: float = 0.004,
    regime_len: tuple[int, int] = (40, 110),
    drift_range: tuple[float, float] = (-0.0012, 0.0015),
) -> pl.DataFrame:
    """A random walk whose drift changes in regimes, so trends form and break.

    Columns: ts (UTC), open, high, low, close, volume. Prices stay positive and
    are rounded to the cent.
    """
    rng = random.Random(seed)
    rows = []
    price = start_price
    drift = 0.0
    left = 0
    for i in range(n_bars):
        if left <= 0:
            drift = rng.uniform(*drift_range)
            left = rng.randint(*regime_len)
        left -= 1
        o = price
        c = o * math.exp(drift + rng.gauss(0.0, bar_vol))
        wick = abs(rng.gauss(0.0, bar_vol * 0.6))
        h = max(o, c) * (1 + wick)
        lo = min(o, c) * (1 - abs(rng.gauss(0.0, bar_vol * 0.6)))
        o, h, lo, c = (round(x, 2) for x in (o, h, lo, c))
        h, lo = max(h, o, c), min(lo, o, c)
        rows.append(
            {
                "ts": SESSION_OPEN_UTC + timedelta(minutes=i),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": int(rng.lognormvariate(9, 0.6)),
            }
        )
        price = c
    return pl.DataFrame(rows)
