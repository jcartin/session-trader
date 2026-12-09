"""Fill model, spread model and fee table (backtester.md 2, 4, 6)."""

from datetime import date, time, timedelta

import pytest
from backtest_helpers import open_utc, session

from session_trader.backtest.broker import BacktestBroker
from session_trader.backtest.config import ExecConfig, SpreadConfig
from session_trader.backtest.fees import FeeSchedule
from session_trader.backtest.spread import SpreadModel

DAY = date(2026, 9, 14)
NOON = time(12, 0)


def broker(spread_pct=0.5, **ex):
    sm = SpreadModel(SpreadConfig(symbol_spread_pct={"AAA": spread_pct}))
    return BacktestBroker(ExecConfig(**ex), sm, FeeSchedule.default())


def bar_session(rows, minute=150):  # 12:00 ET, away from the widened edges
    return session("AAA", DAY, rows, start_minute=minute)


# spread ------------------------------------------------------------------------
def test_prior_by_price_band_and_edge_widening():
    sm = SpreadModel(SpreadConfig())
    assert sm.spread_frac("X", 2.0, NOON) == (0.015, "prior")
    assert sm.spread_frac("X", 4.0, NOON) == (0.010, "prior")
    assert sm.spread_frac("X", 4.0, time(9, 40))[0] == pytest.approx(0.015)
    assert sm.spread_frac("X", 4.0, time(15, 50))[0] == pytest.approx(0.015)
    assert sm.spread_frac("X", 4.0, time(15, 44))[0] == pytest.approx(0.010)


def test_measured_spread_wins_and_quotes_are_on_ticks():
    sm = SpreadModel(SpreadConfig(symbol_spread_pct={"aaa": 0.2}))
    bid, ask, src = sm.quote("AAA", 4.00, NOON)
    assert src == "symbol"
    assert (bid, ask) == (3.99, 4.01)
    bid, ask, _ = sm.quote("AAA", 4.005, NOON)  # never narrower than one tick
    assert ask - bid >= 0.01 - 1e-9


# entries -----------------------------------------------------------------------
def submit_entry(b, s, limit, qty=100, stop=1.90):
    b.submit_entry(1, "AAA", qty, limit, stop, s.ts[0])


def test_entry_fills_at_ask_when_ask_is_inside_limit():
    b = broker(spread_pct=0.5)  # half spread 0.25 percent
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000)])
    submit_entry(b, s, limit=2.02)
    (f,) = b.process_bar(s, 0, DAY)
    assert (f.kind, f.price, f.qty) == ("entry", 2.01, 100)  # ask around 2.00 is 2.01


def test_entry_needs_one_tick_through_the_limit_on_bar_only_path():
    b = broker(spread_pct=0.5)
    s = bar_session([(2.10, 2.12, 2.00, 2.05, 100_000)])
    submit_entry(b, s, limit=2.01)  # ask at the low (2.00) is 2.01: touches, no fill
    assert b.process_bar(s, 0, DAY) == []
    b = broker(spread_pct=0.5)
    s = bar_session([(2.10, 2.12, 1.98, 2.05, 100_000)])
    submit_entry(b, s, limit=2.01)  # ask at the low (1.98) is 1.99: one tick through
    (f,) = b.process_bar(s, 0, DAY)
    assert f.price == 2.01


def test_participation_cap_and_one_bar_time_in_force():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 2_000), (2.00, 2.02, 1.99, 2.01, 100_000)])
    submit_entry(b, s, limit=2.05, qty=100)
    (f,) = b.process_bar(s, 0, DAY)
    assert f.qty == 40  # 2 percent of 2,000
    assert b.process_bar(s, 1, DAY) == []  # remainder cancelled after one bar
    assert b.open_qty(1) == 40


def test_entry_is_not_evaluated_against_the_signal_bar():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000), (2.00, 2.02, 1.99, 2.01, 100_000)])
    b.submit_entry(1, "AAA", 100, 2.05, 1.90, s.ts[1])  # placed when bar 0 completes
    assert b.process_bar(s, 0, DAY) == []
    assert len(b.process_bar(s, 1, DAY)) == 1


# stops -------------------------------------------------------------------------
def test_stop_fills_below_the_stop_price():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000), (1.98, 1.98, 1.90, 1.92, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.95)
    b.process_bar(s, 0, DAY)
    (f,) = b.process_bar(s, 1, DAY)
    # ref = min(open 1.98, stop 1.95) = 1.95; gap = max(0.01, 0.5 * (1.95 - 1.90)) = 0.025
    assert f.kind == "stop" and f.price == pytest.approx(1.92)
    assert f.price < 1.95


def test_stop_on_gap_down_fills_below_the_open():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000), (1.80, 1.85, 1.78, 1.84, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.95)
    b.process_bar(s, 0, DAY)
    (f,) = b.process_bar(s, 1, DAY)
    # ref = open 1.80; gap = max(tick, 0.5 * (1.80 - 1.78)) = 0.01
    assert f.price == pytest.approx(1.79)


def test_stop_never_assumes_the_stop_price():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000), (1.95, 1.97, 1.95, 1.96, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.95)
    b.process_bar(s, 0, DAY)
    (f,) = b.process_bar(s, 1, DAY)
    assert f.price == pytest.approx(1.94)


# exit ladder -------------------------------------------------------------------
def opened(b, s):
    submit_entry(b, s, limit=2.50, stop=1.50)
    b.process_bar(s, 0, DAY)


def test_ladder_steps_three_ticks_per_bar_and_fills_at_rung():
    b = broker(spread_pct=0.5)
    s = bar_session([(2.10, 2.12, 2.09, 2.10, 100_000),
                     (2.09, 2.09, 2.05, 2.06, 100_000),
                     (2.06, 2.09, 2.05, 2.07, 100_000)])
    opened(b, s)
    b.submit_exit(1, "AAA", b0=2.10, now=s.ts[1], flatten=False)
    # bar 1: rungs 2.10, 2.09, 2.08; bid at the high (2.09) is 2.08, which clears none
    assert b.process_bar(s, 1, DAY) == []
    # bar 2: rungs 2.07, 2.06, 2.05; bid at high (2.09) is 2.08, clears 2.07 by a tick
    (f,) = b.process_bar(s, 2, DAY)
    assert (f.kind, f.price) == ("exit", 2.07)


def test_flatten_goes_marketable_near_the_close():
    b = broker()
    rows = [(2.10, 2.12, 2.09, 2.10, 100_000)] * 3
    s = session("AAA", DAY, rows, start_minute=386)  # 15:56, 15:57, 15:58
    opened(b, s)
    b.submit_exit(1, "AAA", b0=2.50, now=s.ts[1], flatten=True)  # unreachable limit
    (f,) = b.process_bar(s, 1, DAY)  # 15:57 opens with 3 minutes left
    assert f.kind == "flatten" and f.price == 2.09


# fees --------------------------------------------------------------------------
def test_sell_fees_sec_taf_and_cat():
    fs = FeeSchedule.default()
    # 2026-09-14: SEC 20.60 per million, TAF 0.000195 per share, CAT 0.000035
    want = 20.60 * 200 * 2.5 / 1e6 + 0.000195 * 200 + 0.000035 * 200
    assert fs.fees("sell", 200, 2.5, date(2026, 9, 14)) == pytest.approx(want)
    assert fs.fees("buy", 200, 2.5, date(2026, 9, 14)) == pytest.approx(0.000035 * 200)


def test_taf_waived_in_q4_2026_and_capped():
    fs = FeeSchedule.default()
    assert fs.rate("finra_taf_per_share_sold", date(2026, 11, 2)) == 0.0
    assert fs.rate("finra_taf_per_share_sold", date(2027, 1, 4)) == 0.000195
    big = fs.fees("sell", 100_000, 2.0, date(2026, 9, 14))
    assert big == pytest.approx(20.60 * 0.2 + 9.79 + 0.000035 * 100_000)


def test_sec_fee_history():
    fs = FeeSchedule.default()
    assert fs.rate("sec_section31_per_million_sold", date(2025, 1, 6)) == 27.80
    assert fs.rate("sec_section31_per_million_sold", date(2025, 6, 2)) == 0.0
    assert fs.rate("sec_section31_per_million_sold", date(2026, 4, 6)) == 20.60
    with pytest.raises(LookupError):
        fs.rate("sec_section31_per_million_sold", date(2023, 6, 1))


def test_fee_yaml_matches_documented_shape(tmp_path):
    p = tmp_path / "fees.yaml"
    p.write_text(
        "- from: 2026-04-04\n  sec_section31_per_million_sold: 20.60\n"
        "- from: 2026-01-01\n  finra_taf_per_share_sold: 0.000195\n  finra_taf_cap_per_trade: 9.79\n"
        "- from: 2026-10-01\n  to: 2026-12-31\n  finra_taf_per_share_sold: 0.0\n"
        "- from: 2026-01-01\n  cat_fee_per_share: 0.000035\n"
        "- commission_per_share: 0.0\n"
    )
    fs = FeeSchedule.from_yaml(p)
    assert fs.rate("finra_taf_per_share_sold", date(2026, 10, 1)) == 0.0
    assert fs.rate("finra_taf_per_share_sold", date(2026, 9, 30)) == 0.000195


def test_unknown_fee_field_is_rejected():
    with pytest.raises(ValueError):
        FeeSchedule([{"from": date(2026, 1, 1), "sec_fee": 1.0}])


_ = (open_utc, timedelta)


# resting target and trailing stop ------------------------------------------------
def test_resting_target_needs_a_tick_through_and_starts_on_the_next_bar():
    b = broker(spread_pct=0.5)
    s = bar_session([(2.00, 2.30, 1.99, 2.01, 100_000),
                     (2.10, 2.22, 2.09, 2.15, 100_000),
                     (2.15, 2.23, 2.12, 2.20, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.90)
    b.process_bar(s, 0, DAY)
    b.set_target(1, "AAA", 2.20, s.ts[1])
    # bar 1: bid at the high (2.22) is 2.21, one tick above 2.20 is needed: 2.21 clears
    (f,) = b.process_bar(s, 1, DAY)
    assert (f.kind, f.price, f.qty) == ("target", 2.20, 100)
    assert b.open_qty(1) == 0 and not b.targets


def test_resting_target_touch_is_not_a_fill_and_gap_up_fills_at_the_bid():
    b = broker(spread_pct=0.5)
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000),
                     (2.10, 2.21, 2.09, 2.15, 100_000),
                     (2.30, 2.32, 2.25, 2.30, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.90)
    b.process_bar(s, 0, DAY)
    b.set_target(1, "AAA", 2.20, s.ts[1])
    assert b.process_bar(s, 1, DAY) == []  # bid at the high is 2.20: only a touch
    (f,) = b.process_bar(s, 2, DAY)
    assert f.price == pytest.approx(2.29)  # bid at the open, better than the limit


def test_stop_wins_when_a_bar_reaches_both():
    b = broker(spread_pct=0.5)
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000), (2.00, 2.40, 1.80, 2.00, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.90)
    b.process_bar(s, 0, DAY)
    b.set_target(1, "AAA", 2.20, s.ts[1])
    (f,) = b.process_bar(s, 1, DAY)
    assert f.kind == "stop" and not b.targets


def test_exit_ladder_cancels_the_target_and_stops_only_rise():
    b = broker()
    s = bar_session([(2.00, 2.02, 1.99, 2.01, 100_000)])
    submit_entry(b, s, limit=2.05, stop=1.90)
    b.process_bar(s, 0, DAY)
    b.set_target(1, "AAA", 2.20, s.ts[0])
    assert not b.raise_stop(1, 1.85)
    assert b.raise_stop(1, 1.957) and b.stops[1].stop == pytest.approx(1.95)
    b.submit_exit(1, "AAA", b0=2.00, now=s.ts[0], flatten=False)
    assert not b.targets
