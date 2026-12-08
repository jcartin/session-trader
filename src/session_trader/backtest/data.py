"""Session bars for replay, loaded from the raw minute store.

Each ``SessionBars`` holds one symbol's regular-session bars for one ET date as
plain lists, which keeps the replay loop simple and fast. Quality flags follow
docs/backtester.md section 7: a bar is flagged when its open or close is
outside its high to low range, or when its close moves more than 50 percent
from the previous bar's close in the same session. Flagged bars stay in the
data; ``MarketContext.bars`` drops them unless asked and the broker never fills
against them.

Split adjustment is not needed yet: strategies read the current session only,
and daily dollar volume (the only cross-session input, for ``adv20``) is
unchanged by a split. The comparison for bad prints is within a session for the
same reason, so a reverse split's first bar is not flagged as a bad print.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from session_trader.marketdata.store import read_minute_bars

ET = ZoneInfo("America/New_York")
BAD_PRINT_MOVE = 0.5
ADV_SESSIONS = 20
ADV_MIN_SESSIONS = 5


@dataclass(slots=True)
class SessionBars:
    symbol: str
    day: date
    ts: list[datetime]  # bar open times, UTC, ascending
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    volume: list[int]
    flagged: list[bool] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.ts)

    def index_at(self, ts: datetime) -> int | None:
        i = bisect_right(self.ts, ts) - 1
        return i if i >= 0 and self.ts[i] == ts else None

    @property
    def dollar_volume(self) -> float:
        return sum(c * v for c, v in zip(self.close, self.volume, strict=True))


def quality_flags(o: list[float], h: list[float], lo: list[float], c: list[float]) -> list[bool]:
    out = []
    for i in range(len(c)):
        bad = not (lo[i] <= o[i] <= h[i] and lo[i] <= c[i] <= h[i])
        if i > 0 and c[i - 1] > 0 and abs(c[i] / c[i - 1] - 1.0) > BAD_PRINT_MOVE:
            bad = True
        out.append(bad)
    return out


def sessions_from_frame(df: pl.DataFrame, symbol: str) -> list[SessionBars]:
    """Split one symbol's regular-session bars into per-ET-date sessions."""
    if df.is_empty():
        return []
    df = df.sort("ts").with_columns(
        pl.col("ts").dt.convert_time_zone("America/New_York").dt.date().alias("_day")
    )
    out = []
    for (day,), part in df.group_by(["_day"], maintain_order=True):
        o, h, lo, c = (part[k].to_list() for k in ("open", "high", "low", "close"))
        out.append(
            SessionBars(
                symbol=symbol,
                day=day,
                ts=part["ts"].to_list(),
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=[int(v or 0) for v in part["volume"].to_list()],
                flagged=quality_flags(o, h, lo, c),
            )
        )
    return out


@dataclass
class MarketData:
    """Everything the replay needs, indexed by ET date then symbol."""

    sessions: dict[date, dict[str, SessionBars]]
    adv20: dict[tuple[str, date], float | None]
    days: list[date]  # sessions inside the requested window, ascending

    @classmethod
    def from_sessions(
        cls, all_sessions: Iterable[SessionBars], start: date, end: date
    ) -> MarketData:
        by_day: dict[date, dict[str, SessionBars]] = {}
        by_symbol: dict[str, list[SessionBars]] = {}
        for s in all_sessions:
            by_day.setdefault(s.day, {})[s.symbol] = s
            by_symbol.setdefault(s.symbol, []).append(s)
        adv: dict[tuple[str, date], float | None] = {}
        for sym, ss in by_symbol.items():
            ss.sort(key=lambda s: s.day)
            dv = [s.dollar_volume for s in ss]
            for i, s in enumerate(ss):
                prior = dv[max(0, i - ADV_SESSIONS) : i]
                adv[(sym, s.day)] = sum(prior) / len(prior) if len(prior) >= ADV_MIN_SESSIONS else None
        days = sorted(d for d in by_day if start <= d <= end)
        return cls(by_day, adv, days)


def load_sessions(
    root: Path,
    symbols: Iterable[str],
    start: date,
    end: date,
    vendor: str = "alpaca",
    lookback_days: int = 40,
) -> list[SessionBars]:
    """Sessions from ``start - lookback_days`` to ``end`` for every symbol."""
    sessions: list[SessionBars] = []
    for sym in symbols:
        df = read_minute_bars(root, sym, start - timedelta(days=lookback_days), end, vendor)
        sessions.extend(sessions_from_frame(df, sym.upper()))
    return sessions


def load_market_data(
    root: Path,
    symbols: Iterable[str],
    start: date,
    end: date,
    vendor: str = "alpaca",
    lookback_days: int = 40,
) -> MarketData:
    """Load bars for ``start`` to ``end`` plus a lookback used only for ``adv20``."""
    return MarketData.from_sessions(
        load_sessions(root, symbols, start, end, vendor, lookback_days), start, end
    )
