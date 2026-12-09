"""breakout_retest signal core and backtester adapter (signal-engine.md 7.6)."""

from datetime import date, timedelta

import pytest
from backtest_helpers import session, synthetic_market, trading_days

from session_trader.backtest.config import BacktestConfig, SpreadConfig
from session_trader.backtest.context import MarketContext
from session_trader.backtest.engine import run_backtest
from session_trader.backtest.report import render
from session_trader.backtest.spread import SpreadModel
from session_trader.backtest.strategy import BreakoutRetestStrategy, OpenPosition
from session_trader.signals import breakout_retest as br
from session_trader.signals.swing import find_pivots
from session_trader.synthetic import regime_walk

DAY = date(2026, 9, 14)

# (high, low, close). Swing highs at 2 (10.5) and 7 (10.3) with k=2 make a falling
# line, 10.3 - 0.04 * (t - 7), known from bar 9. Bar 11 breaks it, bar 12 retests
# it (low 10.12 vs line 10.10), bar 13 closes above the retest high, bar 14 above
# the break high, and bar 16 reaches 2R.
BARS = [
    (10.0, 9.8, 9.9),
    (10.2, 9.9, 10.0),
    (10.5, 10.1, 10.2),
    (10.2, 9.9, 10.0),
    (10.0, 9.7, 9.8),
    (9.9, 9.6, 9.7),
    (10.0, 9.7, 9.8),
    (10.3, 9.9, 10.1),
    (10.1, 9.8, 9.9),
    (9.9, 9.6, 9.7),
    (10.0, 9.7, 9.9),
    (10.4, 10.0, 10.35),
    (10.3, 10.12, 10.2),
    (10.35, 10.15, 10.33),
    (10.5, 10.3, 10.45),
    (10.7, 10.4, 10.6),
    (10.9, 10.6, 10.85),
    (10.9, 10.7, 10.8),
]
P = br.BreakoutRetestParams(pivot_k=2, min_line_bars=4)


def ohlc(bars):
    h, lo, c = (list(x) for x in zip(*bars, strict=True))
    o = [min(max(x, b), a) for x, a, b in zip([c[0], *c[:-1]], h, lo, strict=True)]
    return o, h, lo, c


def walk(bars, volumes=None, **kw):
    o, h, lo, c = ohlc(bars)
    return br.run(o, h, lo, c, P.model_copy(update=kw), volumes)


def marks(r):
    return [(e.kind, e.index) for e in r.events]


def test_retest_high_confirmation_enters_and_reaches_target():
    r = walk(BARS)
    assert marks(r) == [("break", 11), ("retest", 12), ("entry", 13), ("exit", 16)]
    e, x = r.events[2], r.events[3]
    assert e.price == 10.33
    assert e.stop == pytest.approx(10.09)  # retest low 10.12 less 0.2%, rounded down
    assert e.target == pytest.approx(10.33 + 2 * 0.24)
    assert x.reason == "target" and r.trades[0].r_multiple > 2


def test_breakout_high_confirmation_waits_for_the_break_high():
    r = walk(BARS, confirm="breakout_high")
    assert ("entry", 14) in marks(r)


def test_rejection_needs_a_strong_close_on_the_retest_bar():
    assert not [e for e in walk(BARS, confirm="rejection").events if e.kind == "entry"]
    bars = list(BARS)
    bars[12] = (10.3, 10.12, 10.27)  # closes in the top of its range
    r = walk(bars, confirm="rejection")
    assert ("entry", 12) in marks(r)


def test_no_retest_no_trade():
    bars = list(BARS)
    bars[12:] = [(10.6 + i / 10, 10.35 + i / 10, 10.5 + i / 10) for i in range(6)]
    r = walk(bars, retest_bars=3)
    assert marks(r) == [("break", 11)]


def test_close_back_under_the_line_kills_the_setup_and_the_line():
    bars = list(BARS)
    bars[12] = (10.3, 9.95, 10.0)  # line 10.10, fail level 10.07
    r = walk(bars)
    assert [k for k, _ in marks(r)] == ["break"]


def test_no_entry_without_a_break_close():
    bars = list(BARS)
    bars[11] = (10.4, 10.0, 10.05)  # wick through the line, close under it
    assert not walk(bars).events


def test_line_must_span_min_line_bars():
    assert not walk(BARS, min_line_bars=6).events


def test_three_touches_require_an_earlier_pivot_near_the_line():
    assert not walk(BARS, min_touches=3).events


def test_no_look_ahead():
    full = walk(BARS)
    for t in range(5, len(BARS)):
        part = walk(BARS[: t + 1])
        want = [e for e in full.events if e.index < t and e.kind != "exit"]
        assert [e for e in part.events if e.index < t and e.kind != "exit"] == want


def test_scale_free():
    a = walk(BARS)
    b = walk([(h * 10, lo * 10, c * 10) for h, lo, c in BARS], stop_buffer_pct=0.002)
    assert marks(a) == marks(b)


def _drive(strat, o, h, lo, c, v=None):
    """Instant fills: what the adapter decides, bar by bar."""
    v = v or [1000] * len(c)
    s = session("AAA", DAY, list(zip(o, h, lo, c, v, strict=True)))
    ctx = MarketContext(DAY, {"AAA": s}, SpreadModel(SpreadConfig(symbol_spread_pct={"AAA": 0.1})))
    events, pos, n = [], None, len(c)
    for t in range(n):
        ctx.advance(s.ts[t] + timedelta(minutes=1))
        ctx.symbol = "AAA"
        cands = strat.on_bar(ctx)
        exited = False
        if pos is not None:
            reason = "stop" if lo[t] <= pos.stop else None
            if reason is None:
                sig = strat.exit_rule(pos, ctx)
                reason = sig.reason if sig else ("end_of_data" if t == n - 1 else None)
            if reason:
                events.append(("exit", t, reason))
                pos, exited = None, True
        if cands and pos is None and not exited and t < n - 1:
            cand = cands[0]
            events.append(("entry", t, cand.stop_price))
            pos = OpenPosition("AAA", 100, c[t], cand.stop_price, ctx.now(), cand)
    return events


def _ref(r):
    return [
        ("entry", e.index, e.stop) if e.kind == "entry" else ("exit", e.index, e.reason)
        for e in r.events
        if e.kind in ("entry", "exit")
    ]


def test_adapter_matches_signal_core_on_fixture():
    o, h, lo, c = ohlc(BARS)
    params = P.model_copy(update={"bar_minutes": 1})
    got = _drive(BreakoutRetestStrategy(params), o, h, lo, c)
    assert got == _ref(br.run(o, h, lo, c, params)) != []


FILTERS = {"min_stop_ticks": 5, "stop_atr_mult": 0.5, "min_break_rvol": 1.2}


@pytest.mark.parametrize("confirm", ["rejection", "retest_high", "breakout_high"])
@pytest.mark.parametrize("filters", [{}, FILTERS])
def test_adapter_matches_signal_core_on_random_walks(confirm, filters):
    params = br.BreakoutRetestParams(bar_minutes=1, pivot_k=2, confirm=confirm, **filters)
    total = 0
    for seed in range(3, 15):
        df = regime_walk(seed=seed, bar_vol=0.004)
        o, h, lo, c, v = (df[k].to_list() for k in ("open", "high", "low", "close", "volume"))
        want = _ref(br.run(o, h, lo, c, params, v))
        assert _drive(BreakoutRetestStrategy(params), o, h, lo, c, v) == want
        total += len(want)
    assert total > 0, "fixtures should produce trades"


def test_engine_runs_breakout_retest_from_config():
    days = trading_days(date(2026, 9, 1), 14)
    data = synthetic_market(["AAA", "BBB"], days)
    params = br.BreakoutRetestParams(pivot_k=2, bar_minutes=1)
    cfg = BacktestConfig(start=days[10], end=days[-1], symbols=("AAA", "BBB"), strategy=params)
    assert isinstance(cfg.strategy, br.BreakoutRetestParams)
    again = BacktestConfig.model_validate_json(cfg.model_dump_json())
    assert again == cfg
    r = run_backtest(cfg, data)
    assert all(t["strategy"] == "breakout_retest" for t in r.trades)
    assert "`breakout_retest`" in render(r, "x")


def test_bar_minutes_must_divide_the_session():
    with pytest.raises(ValueError):
        br.BreakoutRetestParams(bar_minutes=7)


@pytest.mark.parametrize("filters", [{}, {**FILTERS, "min_break_rvol": 1.0, "rvol_window": 4}])
def test_five_minute_bars_match_signal_core_on_aggregated_bars(filters):
    params = br.BreakoutRetestParams(bar_minutes=5, pivot_k=2, **filters)
    total = 0
    for seed in range(3, 63):
        df = regime_walk(seed=seed, bar_vol=0.006)
        o, h, lo, c, v = (df[k].to_list() for k in ("open", "high", "low", "close", "volume"))
        s = session("AAA", DAY, list(zip(o, h, lo, c, v, strict=True)))
        spread = SpreadModel(SpreadConfig(symbol_spread_pct={"AAA": 0.1}))
        ctx = MarketContext(DAY, {"AAA": s}, spread)
        strat = BreakoutRetestStrategy(params)
        got = []
        for t in range(len(s)):
            ctx.advance(s.ts[t] + timedelta(minutes=1))
            ctx.symbol = "AAA"
            got += [(x.inputs["bar_index"], x.stop_price) for x in strat.on_bar(ctx)]
        h5 = [max(h[k : k + 5]) for k in range(0, len(c), 5)]
        l5 = [min(lo[k : k + 5]) for k in range(0, len(c), 5)]
        c5 = [c[k + 4] for k in range(0, len(c), 5)]
        v5 = [sum(v[k : k + 5]) for k in range(0, len(c), 5)]
        tracker, want = br.RetestTracker(params), []
        piv = find_pivots(h5, l5, 2)
        for t in range(len(c5)):
            e = tracker.step(t, h5, l5, c5, [p for p in piv if p.confirmed_at <= t], v5)
            if e is not None:
                want.append((t, e.stop))
        assert got == want
        total += len(want)
    assert total > 0


def test_min_stop_ticks_widens_the_stop_and_moves_the_target():
    e = next(x for x in walk(BARS, min_stop_ticks=30).events if x.kind == "entry")
    assert e.stop == pytest.approx(10.03)
    assert e.target == pytest.approx(10.33 + 2 * 0.30)


def test_atr_floor_on_the_stop():
    _, h, lo, c = ohlc(BARS)
    atr = br.average_true_range(h, lo, c, 13, 5)
    e = next(x for x in walk(BARS, stop_atr_mult=2.0, atr_window=5).events if x.kind == "entry")
    assert 10.33 - e.stop >= 2.0 * atr - 1e-9
    assert e.stop < 10.09


def test_break_needs_relative_volume_when_asked():
    flat = [1000] * len(BARS)
    assert not walk(BARS, flat, min_break_rvol=1.5, rvol_window=5).events
    loud = list(flat)
    loud[11] = 3000
    r = walk(BARS, loud, min_break_rvol=1.5, rvol_window=5)
    assert ("entry", 13) in marks(r)
    with pytest.raises(ValueError):
        walk(BARS, None, min_break_rvol=1.5)


# 0.3.0: resting target, trailing stop, trend filters ----------------------------
def test_resting_target_exits_on_the_bar_that_trades_through_it():
    # target 10.33 + 1.5 * 0.24 = 10.69: bar 15 reaches 10.7 but closes at 10.6
    close = walk(BARS, target_r=1.5)
    limit = walk(BARS, target_r=1.5, exit_fill="limit")
    assert marks(close)[-1] == ("exit", 16)
    assert marks(limit)[-1] == ("exit", 15)
    x = limit.events[-1]
    assert x.reason == "target" and x.price == pytest.approx(10.69)


def test_trail_stop_rises_after_the_trigger_and_never_falls():
    p = P.model_copy(update={"trail_trigger_r": 1.0, "trail_r": 0.5})
    assert br.trail_stop(10.0, 9.8, 9.8, 10.19, p) == 9.8  # below +1R
    assert br.trail_stop(10.0, 9.8, 9.8, 10.2, p) == pytest.approx(10.1)
    assert br.trail_stop(10.0, 9.8, 10.15, 10.2, p) == pytest.approx(10.15)
    off = P.model_copy(update={"trail_trigger_r": 0.0})
    assert br.trail_stop(10.0, 9.8, 9.8, 11.0, off) == 9.8


def test_trailing_stop_in_the_signal_core():
    # entry 10.33, R 0.24; bar 14 high 10.5 is under +1R (10.57); bar 15's 10.7 is
    # over it, so the stop moves to 10.7 - 0.24 = 10.46 and bar 16's low 10.6 holds.
    bars = list(BARS)
    bars[16] = (10.75, 10.4, 10.45)
    r = walk(bars, trail_trigger_r=1.0, target_r=5.0)
    x = r.events[-1]
    assert (x.kind, x.index, x.reason) == ("exit", 16, "stop")
    assert x.price == pytest.approx(10.46)
    assert r.trades[0].r_multiple > 0


@pytest.mark.parametrize(
    ("state", "wanted", "ok"),
    [("up", "any", True), ("unknown", "any", True), ("up", "up", True), ("range", "up", False),
     ("down", "down", True), ("range", "not_down", True), ("down", "not_down", False),
     ("unknown", "not_up", False)],
)
def test_trend_ok(state, wanted, ok):
    assert br.trend_ok(state, wanted) is ok


def test_trend_filter_needs_an_oracle_and_blocks_unknown_structure():
    from session_trader.backtest.trend import TrendOracle

    params = P.model_copy(update={"bar_minutes": 1, "hour_trend": "up"})
    with pytest.raises(ValueError):
        BreakoutRetestStrategy(params)
    o, h, lo, c = ohlc(BARS)
    assert _drive(BreakoutRetestStrategy(params, TrendOracle({})), o, h, lo, c) == []
    assert _drive(BreakoutRetestStrategy(P.model_copy(update={"bar_minutes": 1})), o, h, lo, c)


def test_engine_with_resting_target_and_trailing_stop():
    days = trading_days(date(2026, 9, 1), 14)
    data = synthetic_market(["AAA", "BBB"], days, base_price=3.5)  # one tick < 0.3 percent
    params = br.BreakoutRetestParams(
        pivot_k=2, bar_minutes=1, exit_fill="limit", target_r=1.0, trail_trigger_r=0.5,
        trail_r=0.5,
    )
    spread = SpreadConfig(symbol_spread_pct={"AAA": 0.1, "BBB": 0.1})
    cfg = BacktestConfig(start=days[10], end=days[-1], symbols=("AAA", "BBB"), strategy=params,
                         spread=spread)
    r = run_backtest(cfg, data)
    reasons = {t["exit_reason"] for t in r.trades}
    assert r.trades and reasons <= {
        "stop", "trail_stop", "target", "max_hold", "flatten", "eod_forced", "exit_rule:line_fail"
    }
    for t in r.trades:  # R stays measured from the initial stop
        if t["exit_reason"] == "target":
            assert t["avg_exit"] >= t["reference_price"]
