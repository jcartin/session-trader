"""Strategy protocol and the ``swing_trendline`` and ``breakout_retest`` adapters
(signal-engine.md 2, 4, 7.5, 7.6).

``Candidate`` carries the subset of the signal-engine.md section 4 schema the
backtester uses; journal ids and the full input snapshot come with the live
engine. The adapter keeps per-symbol state inside the instance, rebuilt from
``MarketContext`` reads only, and makes its decisions with the same
``entry_decision`` and ``exit_decision`` functions as ``swing_trendline.run``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from session_trader.backtest.context import MarketContext
from session_trader.backtest.data import ET
from session_trader.backtest.spread import round_down
from session_trader.backtest.trend import TrendOracle
from session_trader.signals import breakout_retest as br
from session_trader.signals import swing_trendline as st
from session_trader.signals.swing import Pivot, pivots_at
from session_trader.signals.trendline import Trendline, support_line, trend_strength


@dataclass(frozen=True, slots=True)
class Candidate:
    ts: datetime
    symbol: str
    strategy: str
    strategy_version: str
    params_hash: str
    reference_price: float
    limit_price: float
    stop_price: float
    confidence: float
    expected_hold: timedelta
    expected_edge_pct: float
    spread_pct: float | None
    inputs: dict[str, Any]
    # a resting sell limit placed when the entry fills (None: no resting target)
    target_price: float | None = None


@dataclass(frozen=True, slots=True)
class ExitSignal:
    reason: str


@dataclass(slots=True)
class OpenPosition:
    """What a strategy may see of a position it owns."""

    symbol: str
    qty: int
    avg_entry: float
    stop: float
    opened_at: datetime
    candidate: Candidate


class Strategy(Protocol):
    name: str
    version: str

    def warmup_bars(self) -> int: ...
    def on_bar(self, ctx: MarketContext) -> list[Candidate]: ...
    def exit_rule(self, position: OpenPosition, ctx: MarketContext) -> ExitSignal | None: ...
    def on_position_closed(self, position: OpenPosition) -> None: ...
    def trail_stop(self, position: OpenPosition, ctx: MarketContext) -> float | None: ...


@dataclass(slots=True)
class _SymbolState:
    day: date
    bucket: int | None = None  # index of the bar being built (bar_minutes > 1)
    acc: list[float] | None = None  # high, low, close, volume of that bar so far
    highs: list[float] = field(default_factory=list)
    lows: list[float] = field(default_factory=list)
    closes: list[float] = field(default_factory=list)
    volumes: list[float] = field(default_factory=list)
    last_ts: datetime | None = None
    known: list[Pivot] = field(default_factory=list)
    last_line_key: tuple[int, int] | None = None
    tracker: br.RetestTracker | None = None  # breakout_retest only


class SwingTrendlineStrategy:
    name = st.NAME
    version = st.VERSION

    def __init__(self, params: st.SwingTrendlineParams | None = None):
        self.params = params or st.SwingTrendlineParams()
        self.params_hash = _params_hash(self.params)
        self._state: dict[str, _SymbolState] = {}

    def warmup_bars(self) -> int:
        return max(2 * self.params.pivot_k + 1, self.params.vol_window + 1)

    def _update(self, ctx: MarketContext, symbol: str) -> tuple[_SymbolState | None, bool]:
        """Fold the newest 1-minute bar in. Returns the state and whether a
        ``bar_minutes`` bar completed with it (always True for 1-minute bars).

        A multi-minute bar is complete when its last minute arrives, or, if that
        minute never prints, when the first minute of a later bar arrives. Bar
        ``k`` covers minutes ``09:30 + k * bar_minutes`` onward.
        """
        s = self._state.get(symbol)
        if s is None or s.day != ctx.day:
            s = self._state[symbol] = _SymbolState(ctx.day)
        last = ctx.bars(symbol, 1)
        if not last or last[0].ts == s.last_ts:
            return (s if s.closes else None), False
        b = last[0]
        s.last_ts = b.ts
        m = self.params.bar_minutes
        if m == 1:
            self._append(s, b.high, b.low, b.close, b.volume)
            return s, True
        et = b.ts.astimezone(ET)
        minute = (et.hour * 60 + et.minute) - (9 * 60 + 30)
        bucket, offset = divmod(minute, m)
        completed = False
        if s.acc is not None and bucket != s.bucket:
            self._append(s, *s.acc)
            completed = True
            s.acc = None
        if s.acc is None:
            s.bucket, s.acc = bucket, [b.high, b.low, b.close, b.volume]
        else:
            s.acc = [max(s.acc[0], b.high), min(s.acc[1], b.low), b.close, s.acc[3] + b.volume]
        if offset == m - 1:
            self._append(s, *s.acc)
            s.acc = None
            completed = True
        return (s if s.closes else None), completed

    def _append(
        self, s: _SymbolState, high: float, low: float, close: float, volume: float
    ) -> None:
        s.highs.append(high)
        s.volumes.append(volume)
        s.lows.append(low)
        s.closes.append(close)
        t = len(s.closes) - 1
        s.known.extend(pivots_at(s.highs, s.lows, t - self.params.pivot_k, self.params.pivot_k))

    def on_bar(self, ctx: MarketContext) -> list[Candidate]:
        symbol = ctx.symbol
        assert symbol is not None
        s, completed = self._update(ctx, symbol)
        if s is None or not completed or len(s.closes) < self.warmup_bars():
            return []
        p = self.params
        t = len(s.closes) - 1
        close = s.closes[t]
        line = support_line(s.known)
        strength = trend_strength(line, s.closes, t, p.vol_window) if line else None
        stop = st.entry_decision(line, strength, close, t, s.last_line_key, p)
        if stop is None or line is None or strength is None:
            return []
        q = ctx.quote(symbol)
        if q is None:
            return []
        limit = round_down(min(q.ask, close * (1 + 0.003)), 0.01)
        spread = q.spread_pct
        edge = 0.5 * (limit - stop) / limit - spread / 100.0
        return [
            Candidate(
                ts=ctx.now(),
                symbol=symbol,
                strategy=self.name,
                strategy_version=self.version,
                params_hash=self.params_hash,
                reference_price=close,
                limit_price=limit,
                stop_price=stop,
                confidence=min(1.0, max(0.2, strength / 0.5)),
                expected_hold=timedelta(minutes=30),
                expected_edge_pct=edge,
                spread_pct=spread,
                inputs={
                    "line_key": st.line_key(line),
                    "p1": (line.p1.index, line.p1.confirmed_at, line.p1.price),
                    "p2": (line.p2.index, line.p2.confirmed_at, line.p2.price),
                    "line_value": line.value_at(t),
                    "strength": strength,
                    "bar_index": t,
                    "quote": (q.bid, q.ask, q.source),
                },
            )
        ]

    def exit_rule(self, position: OpenPosition, ctx: MarketContext) -> ExitSignal | None:
        s = self._state.get(position.symbol)
        if s is None or s.day != ctx.day or not s.closes:
            return None
        t = len(s.closes) - 1
        reason = st.exit_decision(support_line(s.known), s.closes[t], t)
        return ExitSignal(reason) if reason else None

    def on_position_closed(self, position: OpenPosition) -> None:
        s = self._state.get(position.symbol)
        if s is not None:
            s.last_line_key = position.candidate.inputs.get("line_key")

    def trail_stop(self, position: OpenPosition, ctx: MarketContext) -> float | None:
        return None


class BreakoutRetestStrategy(SwingTrendlineStrategy):
    """Adapter for ``breakout_retest``; reuses the bar building and pivots above.

    Every completed bar steps the same ``RetestTracker`` that
    ``breakout_retest.run`` uses. Exits beyond the broker's stop come from
    ``breakout_retest.exit_decision`` with the line and target recorded in
    the candidate, evaluated on the latest completed ``bar_minutes`` bar.
    """

    name = br.NAME
    version = br.VERSION

    def __init__(
        self, params: br.BreakoutRetestParams | None = None, trend: TrendOracle | None = None
    ):
        self.params = params or br.BreakoutRetestParams()  # type: ignore[assignment]
        self.params_hash = _params_hash(self.params)
        self._state: dict[str, _SymbolState] = {}
        p = self.params
        if (p.hour_trend != "any" or p.week_trend != "any") and trend is None:  # type: ignore[attr-defined]
            raise ValueError("hour_trend/week_trend filters need a TrendOracle")
        self.trend = trend

    def warmup_bars(self) -> int:
        return self.params.warmup_bars()  # type: ignore[attr-defined]

    def on_bar(self, ctx: MarketContext) -> list[Candidate]:
        symbol = ctx.symbol
        assert symbol is not None
        s, completed = self._update(ctx, symbol)
        if s is None or not completed:
            return []
        p: br.BreakoutRetestParams = self.params  # type: ignore[assignment]
        if s.tracker is None:
            s.tracker = br.RetestTracker(p)
        t = len(s.closes) - 1
        e = s.tracker.step(t, s.highs, s.lows, s.closes, s.known, s.volumes)
        if e is None:
            return []
        trend: dict[str, str] = {}
        if self.trend is not None:
            for level, wanted in (("hour", p.hour_trend), ("week", p.week_trend)):
                trend[level] = self.trend.structure(symbol, level, ctx.now())
                if not br.trend_ok(trend[level], wanted):
                    return []
        q = ctx.quote(symbol)
        if q is None:
            return []
        limit = round_down(min(q.ask, e.price * (1 + 0.003)), 0.01)
        if limit <= e.stop:
            return []
        spread = q.spread_pct
        edge = (e.target - limit) / limit - spread / 100.0
        line = e.line
        return [
            Candidate(
                ts=ctx.now(),
                symbol=symbol,
                strategy=self.name,
                strategy_version=self.version,
                params_hash=self.params_hash,
                reference_price=e.price,
                limit_price=limit,
                stop_price=e.stop,
                confidence=1.0,
                expected_hold=timedelta(minutes=30),
                expected_edge_pct=edge,
                spread_pct=spread,
                inputs={
                    "line_key": br.line_key(line),
                    "p1": (line.p1.index, line.p1.confirmed_at, line.p1.price),
                    "p2": (line.p2.index, line.p2.confirmed_at, line.p2.price),
                    "line": line,
                    "line_value": line.value_at(t),
                    "break_index": e.break_index,
                    "retest_index": e.retest_index,
                    "retest_low": e.retest_low,
                    "target": e.target,
                    "bar_index": t,
                    "quote": (q.bid, q.ask, q.source),
                    "trend": trend,
                },
                target_price=e.target if p.exit_fill == "limit" else None,
            )
        ]

    def exit_rule(self, position: OpenPosition, ctx: MarketContext) -> ExitSignal | None:
        s = self._state.get(position.symbol)
        if s is None or s.day != ctx.day or not s.closes:
            return None
        inputs = position.candidate.inputs
        line: Trendline = inputs["line"]
        t = len(s.closes) - 1
        p: br.BreakoutRetestParams = self.params  # type: ignore[assignment]
        reason = br.exit_decision(line, inputs["target"], s.closes[t], t, p)
        return ExitSignal(reason) if reason else None

    def on_position_closed(self, position: OpenPosition) -> None:
        pass  # one attempt per line is enforced by the tracker

    def trail_stop(self, position: OpenPosition, ctx: MarketContext) -> float | None:
        """The trailed stop (``breakout_retest.trail_stop``) from completed
        ``bar_minutes`` bars after the signal bar, or None when it does not move."""
        p: br.BreakoutRetestParams = self.params  # type: ignore[assignment]
        if p.trail_trigger_r <= 0:
            return None
        s = self._state.get(position.symbol)
        if s is None or s.day != ctx.day:
            return None
        t0 = position.candidate.inputs["bar_index"]
        after = s.highs[t0 + 1 :]
        if not after:
            return None
        c = position.candidate
        new = br.trail_stop(position.avg_entry, c.stop_price, position.stop, max(after), p)
        return new if new > position.stop + 1e-9 else None


def make_strategy(
    params: st.SwingTrendlineParams | br.BreakoutRetestParams, trend: TrendOracle | None = None
) -> Strategy:
    if isinstance(params, br.BreakoutRetestParams):
        return BreakoutRetestStrategy(params, trend)
    return SwingTrendlineStrategy(params)


def _params_hash(params: st.SwingTrendlineParams | br.BreakoutRetestParams) -> str:
    import hashlib

    return hashlib.sha256(params.model_dump_json().encode()).hexdigest()[:16]
