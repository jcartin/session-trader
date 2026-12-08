"""Alpaca market-data adapter: historical bars only.

Read-only by construction: it builds a ``StockHistoricalDataClient`` and
nothing else, so it cannot reach a trading or order endpoint. Keys come from
the environment (or ``.env``) on the operator's machine; the agent's
environment has none (CLAUDE.md).

Bars are requested unadjusted (``Adjustment.RAW``), as docs/data-layer.md
section 4 requires; adjustment happens on read.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl

from session_trader.marketdata.store import conform

ET = ZoneInfo("America/New_York")
VENDOR = "alpaca"
# The free plan refuses SIP data from the most recent 15 minutes.
RECENT_DATA_LAG = timedelta(minutes=20)


def bars_to_frame(bars_by_symbol: Mapping[str, Iterable[Any]]) -> pl.DataFrame:
    """Convert alpaca-py ``BarSet.data`` (symbol -> list of Bar) to MINUTE_SCHEMA."""
    rows = [
        {
            "symbol": sym,
            "ts": b.timestamp,
            "open": float(b.open),
            "high": float(b.high),
            "low": float(b.low),
            "close": float(b.close),
            "volume": int(b.volume),
            "trade_count": None if b.trade_count is None else int(b.trade_count),
            "vwap": None if b.vwap is None else float(b.vwap),
            "vendor": VENDOR,
        }
        for sym, series in bars_by_symbol.items()
        for b in series
    ]
    if not rows:
        return conform(
            pl.DataFrame(
                schema={
                    "symbol": pl.String,
                    "ts": pl.Datetime("us", "UTC"),
                    "open": pl.Float64,
                    "high": pl.Float64,
                    "low": pl.Float64,
                    "close": pl.Float64,
                    "volume": pl.Int64,
                    "vendor": pl.String,
                }
            )
        )
    return conform(pl.DataFrame(rows))


def session_window(
    start: date, end: date, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """UTC request window covering ET dates ``start`` to ``end``, clipped to now minus the lag."""
    if end < start:
        raise ValueError("end before start")
    t0 = datetime.combine(start, time(4, 0), ET).astimezone(UTC)
    t1 = datetime.combine(end + timedelta(days=1), time(0, 0), ET).astimezone(UTC)
    limit = (now or datetime.now(UTC)) - RECENT_DATA_LAG
    return t0, min(t1, limit)


class AlpacaBars:
    """Thin wrapper over alpaca-py's historical stock client."""

    def __init__(self, feed: str | None = None) -> None:
        try:
            from alpaca.data.enums import DataFeed
            from alpaca.data.historical import StockHistoricalDataClient
        except ImportError:  # pragma: no cover
            sys.exit("alpaca-py is not installed. Run: pip install -e .")
        from dotenv import load_dotenv

        load_dotenv()
        key, secret = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
        if not key or not secret:
            sys.exit(
                "Set ALPACA_API_KEY and ALPACA_SECRET_KEY in .env (see README, Running phase 0)"
            )
        name = (feed or os.getenv("ALPACA_FEED", "sip")).lower()
        self.feed = DataFeed(name)
        self._client = StockHistoricalDataClient(key, secret)

    def minute_bars(self, symbols: list[str], start: date, end: date) -> pl.DataFrame:
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        t0, t1 = session_window(start, end)
        if t1 <= t0:
            return bars_to_frame({})
        req = StockBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame.Minute,
            start=t0,
            end=t1,
            adjustment=Adjustment.RAW,
            feed=self.feed,
        )
        return bars_to_frame(self._client.get_stock_bars(req).data)

    def daily_bars(
        self, symbols: list[str], start: date, end: date, adjustment: str = "split"
    ) -> pl.DataFrame:
        """Daily bars, split-adjusted by default (see ``store.DAILY_ADJUSTMENT``).

        Higher-timeframe trendlines span years, and $1 to $5 names reverse
        split often, so unadjusted daily history would put cliffs in every
        monthly chart. Minute bars stay raw.
        """
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        t0, t1 = session_window(start, end)
        if t1 <= t0:
            return bars_to_frame({})
        req = StockBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame.Day,
            start=t0,
            end=t1,
            adjustment=Adjustment(adjustment),
            feed=self.feed,
        )
        return bars_to_frame(self._client.get_stock_bars(req).data)
