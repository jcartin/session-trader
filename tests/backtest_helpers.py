"""Shared builders for backtest tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import polars as pl

from session_trader.backtest.data import MarketData, SessionBars, quality_flags, sessions_from_frame
from session_trader.synthetic import regime_walk


def trading_days(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def open_utc(day: date) -> datetime:
    # 09:30 ET; tests use dates in EDT (before early November) or EST explicitly.
    hour = 13 if day.month in range(4, 11) else 14
    return datetime(day.year, day.month, day.day, hour, 30, tzinfo=UTC)


def synthetic_market(symbols: list[str], days: list[date], warm: int = 10,
                     volume_mult: int = 20, base_price: float = 2.0) -> MarketData:
    sess = []
    for j, sym in enumerate(symbols):
        for k, day in enumerate(days):
            df = regime_walk(seed=100 * j + k, start_price=base_price + j, bar_vol=0.003)
            o = open_utc(day)
            df = df.with_columns(
                ts=pl.datetime_range(o, o + timedelta(minutes=389), "1m", time_zone="UTC"),
                volume=pl.col("volume") * volume_mult,
            )
            sess += sessions_from_frame(df, sym)
    return MarketData.from_sessions(sess, days[warm], days[-1])


def session(symbol: str, day: date, rows: list[tuple[float, float, float, float, int]],
            start_minute: int = 0) -> SessionBars:
    o0 = open_utc(day) + timedelta(minutes=start_minute)
    o, h, lo, c, v = (list(x) for x in zip(*rows, strict=True))
    return SessionBars(symbol, day, [o0 + timedelta(minutes=i) for i in range(len(rows))],
                       o, h, lo, c, v, quality_flags(o, h, lo, c))
