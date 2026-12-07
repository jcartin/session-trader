"""``MarketContext``: the only read path to market data (signal-engine.md 3).

The look-ahead guard (signal-engine.md 3.1): the clock is the replay clock. A
bar whose open time is ``T`` completes at ``T + 1 minute``, so ``bars`` returns
only bars with open time at or before ``now() - 1 minute``. Any read with an
explicit timestamp after ``now()`` raises ``LookAheadError``, and the clock
never moves backwards.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from session_trader.backtest.data import ET, SessionBars
from session_trader.backtest.spread import SpreadModel

BAR = timedelta(minutes=1)
STALE_QUOTE = timedelta(seconds=60)


class LookAheadError(RuntimeError):
    """A component asked for data from after the current replay clock."""


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True, slots=True)
class Quote:
    bid: float
    ask: float
    ts: datetime
    source: str

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_pct(self) -> float:
        return (self.ask - self.bid) / self.mid * 100.0


class MarketContext:
    def __init__(
        self,
        day: date,
        sessions: dict[str, SessionBars],
        spread: SpreadModel,
        adv20: dict[tuple[str, date], float | None] | None = None,
    ):
        self.day = day
        self._sessions = sessions
        self._spread = spread
        self._adv20 = adv20 or {}
        self._now: datetime | None = None
        self._cut: dict[str, int] = {s: 0 for s in sessions}
        self.symbol: str | None = None

    # clock ---------------------------------------------------------------
    def advance(self, now: datetime) -> None:
        if self._now is not None and now < self._now:
            raise LookAheadError(f"clock moved backwards: {now} < {self._now}")
        self._now = now
        bound = now - BAR
        for sym, s in self._sessions.items():
            self._cut[sym] = bisect_right(s.ts, bound)

    def now(self) -> datetime:
        if self._now is None:
            raise RuntimeError("clock not started")
        return self._now

    def now_et(self) -> datetime:
        return self.now().astimezone(ET)

    def _guard(self, ts: datetime) -> None:
        if ts > self.now():
            raise LookAheadError(f"read at {ts} is after now {self.now()}")

    # bars ----------------------------------------------------------------
    def _completed(self, symbol: str) -> tuple[SessionBars | None, int]:
        s = self._sessions.get(symbol)
        return s, (self._cut.get(symbol, 0) if s is not None else 0)

    def bars(self, symbol: str, n: int, include_flagged: bool = False) -> list[Bar]:
        """Last ``n`` completed bars of today's session, oldest first."""
        s, cut = self._completed(symbol)
        if s is None or n <= 0:
            return []
        out: list[Bar] = []
        i = cut - 1
        while i >= 0 and len(out) < n:
            if include_flagged or not s.flagged[i]:
                out.append(Bar(s.ts[i], s.open[i], s.high[i], s.low[i], s.close[i], s.volume[i]))
            i -= 1
        out.reverse()
        return out

    def bars_until(self, symbol: str, ts: datetime) -> list[Bar]:
        """Completed bars with open time at or before ``ts - 1 minute``."""
        self._guard(ts)
        return [b for b in self.bars(symbol, 10_000) if b.ts + BAR <= ts]

    def last_bar_ts(self, symbol: str) -> datetime | None:
        s, cut = self._completed(symbol)
        return s.ts[cut - 1] if s is not None and cut > 0 else None

    def staleness(self, symbol: str) -> timedelta | None:
        ts = self.last_bar_ts(symbol)
        return None if ts is None else self.now() - (ts + BAR)

    def trailing_volume(self, symbol: str, minutes: int) -> int:
        s, cut = self._completed(symbol)
        if s is None:
            return 0
        lo = self.now() - timedelta(minutes=minutes) - BAR
        return sum(s.volume[i] for i in range(cut) if s.ts[i] > lo)

    # quotes --------------------------------------------------------------
    def quote(self, symbol: str) -> Quote | None:
        """Synthetic quote around the last close; None if it is older than 60 s."""
        s, cut = self._completed(symbol)
        if s is None or cut == 0:
            return None
        bar_end = s.ts[cut - 1] + BAR
        if self.now() - bar_end > STALE_QUOTE:
            return None
        bid, ask, source = self._spread.quote(symbol, s.close[cut - 1], self.now_et().time())
        return Quote(bid, ask, bar_end, source)

    def spread_pct(self, symbol: str) -> float | None:
        q = self.quote(symbol)
        return None if q is None else q.spread_pct

    # reference and halts -------------------------------------------------
    def adv20(self, symbol: str) -> float | None:
        return self._adv20.get((symbol, self.day))

    def is_halted(self, symbol: str) -> bool:
        return False  # halt simulation arrives in slice B

    def last_halt_age(self, symbol: str) -> timedelta | None:
        return None
