import math

import pytest
from pydantic import ValidationError

from session_trader.signals.swing import Pivot, confirmed_by, find_pivots
from session_trader.signals.swing_trendline import SwingTrendlineParams, run
from session_trader.signals.trendline import (
    Trendline,
    resistance_line,
    return_volatility,
    support_line,
    trend_strength,
)
from session_trader.synthetic import regime_walk
from session_trader.viz.trendline_chart import render_html


def ohlc(df):
    return [df[c].to_list() for c in ("open", "high", "low", "close")]


# --- pivots -----------------------------------------------------------------


def test_pivot_low_found_and_confirmed_k_bars_later():
    lows = [5, 4, 3, 2, 3, 4, 5]
    highs = [x + 1 for x in lows]
    piv = [p for p in find_pivots(highs, lows, 2) if p.kind == "low"]
    assert piv == [Pivot(3, 5, 2.0, "low")]


def test_pivot_not_known_before_confirmation():
    lows = [5, 4, 3, 2, 3, 4, 5]
    highs = [x + 1 for x in lows]
    piv = find_pivots(highs, lows, 2)
    assert [p for p in confirmed_by(piv, 4) if p.kind == "low"] == []
    assert len([p for p in confirmed_by(piv, 5) if p.kind == "low"]) == 1


def test_equal_lows_yield_one_pivot():
    lows = [5, 4, 2, 2, 4, 5, 6]
    highs = [x + 1 for x in lows]
    piv = [p for p in find_pivots(highs, lows, 2) if p.kind == "low"]
    assert [p.index for p in piv] == [2]


def test_pivot_high_mirrors_low():
    highs = [1, 2, 3, 4, 3, 2, 1]
    lows = [x - 0.5 for x in highs]
    piv = [p for p in find_pivots(highs, lows, 2) if p.kind == "high"]
    assert piv == [Pivot(3, 5, 4.0, "high")]


def test_pivot_k_must_be_positive():
    with pytest.raises(ValueError):
        find_pivots([1.0], [1.0], 0)


# --- lines and strength ------------------------------------------------------


def test_support_line_requires_higher_lows():
    a, b = Pivot(10, 13, 2.00, "low"), Pivot(20, 23, 2.10, "low")
    line = support_line([a, b])
    assert line is not None
    assert line.slope == pytest.approx(0.01)
    assert line.value_at(30) == pytest.approx(2.20)
    assert support_line([b, Pivot(30, 33, 2.05, "low")]) is None  # lower low


def test_support_line_uses_last_two_lows_only():
    piv = [
        Pivot(5, 8, 1.5, "low"),
        Pivot(10, 13, 2.0, "low"),
        Pivot(12, 15, 3, "high"),
        Pivot(20, 23, 2.1, "low"),
    ]
    line = support_line(piv)
    assert (line.p1.index, line.p2.index) == (10, 20)


def test_resistance_line_requires_lower_highs():
    a, b = Pivot(10, 13, 3.0, "high"), Pivot(20, 23, 2.8, "high")
    assert resistance_line([a, b]).slope == pytest.approx(-0.02)
    assert resistance_line([b, Pivot(30, 33, 2.9, "high")]) is None


def test_strength_is_scale_free():
    """Scaling every price by a constant leaves strength unchanged."""
    closes = [2 + 0.01 * i + 0.02 * math.sin(i) for i in range(60)]
    line = Trendline("support", Pivot(10, 13, 2.05, "low"), Pivot(30, 33, 2.20, "low"))
    s1 = trend_strength(line, closes, 50, 30)
    scaled = Trendline("support", Pivot(10, 13, 20.5, "low"), Pivot(30, 33, 22.0, "low"))
    s2 = trend_strength(scaled, [c * 10 for c in closes], 50, 30)
    assert s1 is not None and s1 > 0
    assert s1 == pytest.approx(s2)


def test_strength_none_until_window_full():
    closes = [2 + 0.01 * i for i in range(10)]
    line = Trendline("support", Pivot(1, 3, 2.0, "low"), Pivot(5, 7, 2.05, "low"))
    assert trend_strength(line, closes, 9, 30) is None
    assert return_volatility([2.0] * 40, 39, 30) is None  # zero volatility


# --- strategy walk -----------------------------------------------------------


def _staircase():
    """Higher lows every 10 bars, then a drop through the line."""
    closes = []
    for leg in range(6):
        base = 2.00 + 0.05 * leg
        closes += [base + 0.01 * j for j in range(6)] + [base + 0.05 - 0.01 * j for j in range(4)]
    closes += [closes[-1] - 0.03 * j for j in range(1, 8)]
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) + 0.005 for o, c in zip(opens, closes, strict=True)]
    lows = [min(o, c) - 0.005 for o, c in zip(opens, closes, strict=True)]
    return opens, highs, lows, closes


def test_staircase_enters_then_exits_on_break():
    p = SwingTrendlineParams(
        pivot_k=2, vol_window=10, min_strength=0.0, max_entry_distance_pct=0.05
    )
    r = run(*_staircase(), params=p)
    kinds = [e.kind for e in r.events]
    assert kinds[0] == "entry"
    assert kinds.count("entry") == kinds.count("exit")
    last = r.events[-1]
    assert last.kind == "exit" and last.reason in {"close_through", "stop", "structure_break"}
    for tr in r.trades:
        assert tr.entry.stop < tr.entry.price
        assert tr.exit.index > tr.entry.index


def test_entry_respects_strength_threshold():
    p = SwingTrendlineParams(pivot_k=2, vol_window=10, min_strength=5.0)
    assert run(*_staircase(), params=p).events == []


def test_stop_rounds_down_to_tick():
    p = SwingTrendlineParams(
        pivot_k=2,
        vol_window=10,
        min_strength=0.0,
        max_entry_distance_pct=0.05,
        stop_buffer_pct=0.0031,
    )
    for e in run(*_staircase(), params=p).events:
        if e.kind == "entry":
            assert round(e.stop * 100) == pytest.approx(e.stop * 100)


@pytest.mark.parametrize("seed", [1, 7, 42])
def test_no_look_ahead(seed):
    """Truncating the future never changes a decision already made."""
    o, h, lo, c = ohlc(regime_walk(seed=seed, n_bars=240))
    full = run(o, h, lo, c)
    for t in range(40, 240, 17):
        part = run(o[: t + 1], h[: t + 1], lo[: t + 1], c[: t + 1])
        # the last bar of a truncated run may force an end_of_data exit
        a = [e for e in full.events if e.index < t]
        b = [e for e in part.events if e.index < t]
        assert a == b
        assert part.lines == full.lines[: t + 1]
        assert part.strength == full.strength[: t + 1]


def test_positions_alternate_and_close_by_end():
    o, h, lo, c = ohlc(regime_walk(seed=3))
    r = run(o, h, lo, c)
    kinds = [e.kind for e in r.events]
    assert kinds == ["entry", "exit"] * (len(kinds) // 2)


def test_no_entry_on_last_bar_and_same_line_not_reused():
    o, h, lo, c = ohlc(regime_walk(seed=11))
    r = run(o, h, lo, c)
    keys = []
    for e in r.events:
        if e.kind == "entry":
            assert e.index < len(c) - 1
            line = r.lines[e.index]
            keys.append((line.p1.index, line.p2.index))
    assert len(keys) == len(set(keys))


def test_params_reject_unknown_and_out_of_range():
    with pytest.raises(ValidationError):
        SwingTrendlineParams(pivot_k=0)
    with pytest.raises(ValidationError):
        SwingTrendlineParams(foo=1)


def test_run_is_deterministic():
    o, h, lo, c = ohlc(regime_walk(seed=5))
    assert run(o, h, lo, c).events == run(o, h, lo, c).events


# --- chart --------------------------------------------------------------------


def test_chart_is_self_contained():
    df = regime_walk(seed=7)
    o, h, lo, c = ohlc(df)
    page = render_html(run(o, h, lo, c), o, h, lo, c, times=df["ts"].to_list(), title="t")
    assert page.startswith("<!DOCTYPE html>")
    assert "http://" not in page.replace("http://www.w3.org", "")
    assert "https://" not in page
    assert "Not a backtest" in page


@pytest.mark.parametrize("seed", range(10))
def test_exit_reasons_match_the_line(seed):
    o, h, lo, c = ohlc(regime_walk(seed=seed))
    r = run(o, h, lo, c)
    for e in r.events:
        if e.reason == "structure_break":
            assert r.lines[e.index] is None
        elif e.reason == "close_through":
            assert c[e.index] < r.lines[e.index].value_at(e.index)
