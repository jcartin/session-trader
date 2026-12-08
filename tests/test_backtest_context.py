"""Look-ahead guard and the strategy adapter (signal-engine.md 3.1, 7.5)."""

from datetime import date, timedelta

import pytest
from backtest_helpers import open_utc, session, synthetic_market, trading_days

from session_trader.backtest.config import BacktestConfig, SpreadConfig
from session_trader.backtest.context import LookAheadError, MarketContext
from session_trader.backtest.engine import run_backtest
from session_trader.backtest.spread import SpreadModel
from session_trader.backtest.strategy import OpenPosition, SwingTrendlineStrategy
from session_trader.signals import swing_trendline as st
from session_trader.synthetic import regime_walk

DAY = date(2026, 9, 14)
SPREAD = SpreadModel(SpreadConfig())


def ctx_with(n: int = 10) -> MarketContext:
    rows = [(2.0 + i / 100, 2.02 + i / 100, 1.99 + i / 100, 2.01 + i / 100, 1000) for i in range(n)]
    return MarketContext(DAY, {"AAA": session("AAA", DAY, rows)}, SPREAD)


def test_bars_only_include_completed_bars():
    ctx = ctx_with()
    t0 = open_utc(DAY)
    ctx.advance(t0 + timedelta(minutes=3))  # bars at 09:30, 09:31, 09:32 are complete
    bars = ctx.bars("AAA", 100)
    assert [b.ts for b in bars] == [t0 + timedelta(minutes=i) for i in range(3)]
    ctx.advance(t0 + timedelta(minutes=3, seconds=59))
    assert len(ctx.bars("AAA", 100)) == 3


def test_reading_the_future_raises():
    ctx = ctx_with()
    now = open_utc(DAY) + timedelta(minutes=5)
    ctx.advance(now)
    with pytest.raises(LookAheadError):
        ctx.bars_until("AAA", now + timedelta(seconds=1))
    assert len(ctx.bars_until("AAA", now)) == 5


def test_clock_never_moves_backwards():
    ctx = ctx_with()
    ctx.advance(open_utc(DAY) + timedelta(minutes=5))
    with pytest.raises(LookAheadError):
        ctx.advance(open_utc(DAY) + timedelta(minutes=4))


def test_quote_goes_stale_after_60_seconds():
    ctx = ctx_with(3)
    ctx.advance(open_utc(DAY) + timedelta(minutes=3))
    assert ctx.quote("AAA") is not None
    ctx.advance(open_utc(DAY) + timedelta(minutes=4, seconds=1))
    assert ctx.quote("AAA") is None


def test_flagged_bars_are_hidden_unless_asked():
    rows = [(2.0, 2.01, 1.99, 2.0, 100), (2.0, 2.01, 1.99, 2.5, 100), (2.0, 2.01, 1.99, 2.0, 100)]
    ctx = MarketContext(DAY, {"AAA": session("AAA", DAY, rows)}, SPREAD)
    ctx.advance(open_utc(DAY) + timedelta(minutes=3))
    assert len(ctx.bars("AAA", 10)) == 2  # close 2.5 is outside the high to low range
    assert len(ctx.bars("AAA", 10, include_flagged=True)) == 3


class Cheater(SwingTrendlineStrategy):
    """Tries to read one minute ahead of the clock."""

    def on_bar(self, ctx):
        ctx.bars_until(ctx.symbol, ctx.now() + timedelta(minutes=1))
        return []


def test_engine_stops_a_strategy_that_reads_ahead():
    days = trading_days(date(2026, 9, 1), 3)
    data = synthetic_market(["AAA"], days, warm=0)
    cfg = BacktestConfig(start=days[0], end=days[-1], symbols=("AAA",))
    with pytest.raises(LookAheadError):
        run_backtest(cfg, data, strategy=Cheater())


@pytest.mark.parametrize("seed", [3, 7, 11, 19])
def test_adapter_matches_signal_core(seed):
    """Driven bar by bar with instant fills, the adapter reproduces ``run``."""
    df = regime_walk(seed=seed)
    o, h, lo, c = (df[k].to_list() for k in ("open", "high", "low", "close"))
    v = [1000] * len(c)
    s = session("AAA", DAY, list(zip(o, h, lo, c, v, strict=True)))
    ctx = MarketContext(DAY, {"AAA": s}, SpreadModel(SpreadConfig(symbol_spread_pct={"AAA": 0.1})))
    strat = SwingTrendlineStrategy()
    events = []
    pos = None
    n = len(c)
    for t in range(n):
        ctx.advance(s.ts[t] + timedelta(minutes=1))
        ctx.symbol = "AAA"
        cands = strat.on_bar(ctx)
        if pos is not None:
            reason = "stop" if lo[t] <= pos.stop else None
            if reason is None:
                sig = strat.exit_rule(pos, ctx)
                reason = sig.reason if sig else ("end_of_data" if t == n - 1 else None)
            if reason:
                events.append(("exit", t, reason))
                strat.on_position_closed(pos)
                pos = None
            continue
        if cands and t < n - 1:
            cand = cands[0]
            events.append(("entry", t, cand.stop_price))
            pos = OpenPosition("AAA", 100, c[t], cand.stop_price, ctx.now(), cand)
    ref = st.run(o, h, lo, c)
    want = [
        ("entry", e.index, e.stop) if e.kind == "entry" else ("exit", e.index, e.reason)
        for e in ref.events
    ]
    assert want, "fixture should produce trades"
    # The adapter waits for warm-up; drop reference trades that start earlier.
    warm = strat.warmup_bars() - 1
    first = next(i for i, e in enumerate(want) if e[0] == "entry" and e[1] >= warm)
    assert events == want[first:]
