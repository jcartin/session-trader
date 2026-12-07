"""Risk chain, one rule at a time (risk-manager.md section 9)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from session_trader.backtest.config import RiskConfig
from session_trader.backtest.context import Quote
from session_trader.backtest.data import ET
from session_trader.backtest.risk import RiskInputs, evaluate
from session_trader.backtest.strategy import Candidate

CFG = RiskConfig()
NOW = datetime(2026, 9, 14, 12, 0, tzinfo=ET)


def cand(limit=2.50, stop=2.40, ref=None):
    return Candidate(
        ts=NOW.astimezone(UTC), symbol="AAA", strategy="t", strategy_version="0", params_hash="x",
        reference_price=ref if ref is not None else limit, limit_price=limit, stop_price=stop,
        confidence=1.0, expected_hold=timedelta(minutes=30), expected_edge_pct=0.01,
        spread_pct=0.4, inputs={},
    )


def inputs(**kw):
    q = Quote(2.49, 2.50, NOW, "symbol")
    base = {
        "now_et": NOW, "equity": 5000.0, "start_of_day_equity": 5000.0, "start_of_week_equity": 5000.0,
        "day_pnl": 0.0, "week_pnl": 0.0, "gross_exposure": 0.0, "pending_notional": 0.0, "open_positions": 0,
        "pending_entries": 0, "symbol_busy": False, "last_exit_age": None, "closed_today": (), "quote": q,
        "quote_age": timedelta(0), "adv20_dollar": 8_000_000.0, "trailing_15m_volume": 60_000,
    }
    base.update(kw)
    return RiskInputs(**base)


def rejected_by(c, s):
    return set(evaluate(c, s, CFG).reasons)


@pytest.mark.parametrize("hhmmss,rule", [((9, 44, 59), "time_gate"), ((9, 45, 0), None),
                                         ((15, 30, 1), "time_gate")])
def test_rm01_03_time_gate(hhmmss, rule):
    now = NOW.replace(hour=hhmmss[0], minute=hhmmss[1], second=hhmmss[2])
    got = rejected_by(cand(), inputs(now_et=now))
    assert ("time_gate" in got) == (rule is not None)


def test_rm04_05_halt_gate():
    assert "halt_gate" in rejected_by(cand(), inputs(last_halt_age=timedelta(minutes=14)))
    assert "halt_gate" not in rejected_by(cand(), inputs(last_halt_age=timedelta(minutes=16)))


def test_rm06_08_spread_gate():
    assert "spread_gate" not in rejected_by(cand(), inputs(quote=Quote(2.00, 2.03, NOW, "s")))
    assert "spread_gate" in rejected_by(cand(), inputs(quote=Quote(2.00, 2.04, NOW, "s")))
    assert "spread_gate" in rejected_by(cand(), inputs(quote_age=timedelta(seconds=6)))


def test_slippage_gate_execution_md_3():
    # ask 2.03 with reference 2.00 is beyond the 0.3 percent budget (EX-02)
    c = cand(limit=2.00, stop=1.90, ref=2.00)
    assert "slippage_gate" in rejected_by(c, inputs(quote=Quote(2.02, 2.03, NOW, "s")))
    assert "slippage_gate" not in rejected_by(c, inputs(quote=Quote(1.99, 2.00, NOW, "s")))


def test_rm09_max_concurrent():
    assert "max_concurrent" in rejected_by(cand(), inputs(open_positions=2, pending_entries=1))


def test_rm10_symbol_cooldown():
    assert "symbol_cooldown" in rejected_by(cand(), inputs(last_exit_age=timedelta(minutes=29)))
    assert "symbol_cooldown" not in rejected_by(cand(), inputs(last_exit_age=timedelta(minutes=31)))


def test_rm11_12_daily_loss_limit():
    assert "daily_loss_limit" in rejected_by(cand(), inputs(day_pnl=-75.00))
    assert "daily_loss_limit" not in rejected_by(cand(), inputs(day_pnl=-74.99))


def test_rm13_weekly_loss_limit():
    assert "weekly_loss_limit" in rejected_by(cand(), inputs(week_pnl=-200.0))


def test_rm14_consecutive_loss_brake():
    assert "consecutive_loss_brake" in rejected_by(cand(), inputs(closed_today=(False,) * 3))
    got = rejected_by(cand(), inputs(closed_today=(False, False, True, False)))
    assert "consecutive_loss_brake" not in got


# risk-manager.md 3.1 worked examples
@pytest.mark.parametrize(
    "limit,stop,adv,vol15,gross,size,binding",
    [
        (2.50, 2.40, 8_000_000, 60_000, 0, 200, "max_notional"),  # A, RM-15
        (1.20, 1.17, 2_500_000, 15_000, 0, 300, "participation_recent"),  # B, RM-16
        (4.80, 4.50, 30_000_000, 200_000, 4_600, 83, "leverage_gate"),  # C
        (3.10, 3.08, 5_000_000, 9_000, 0, 161, "max_notional"),  # D
    ],
)
def test_sizing_worked_examples(limit, stop, adv, vol15, gross, size, binding):
    q = Quote(round(limit - 0.01, 2), limit, NOW, "s")
    d = evaluate(cand(limit, stop), inputs(adv20_dollar=adv, trailing_15m_volume=vol15,
                                           gross_exposure=gross, quote=q), CFG)
    assert d.allow, d.reasons
    assert d.size == size
    caps = {r.rule: r.size_cap for r in d.results if r.size_cap is not None}
    assert caps[binding] == size


def test_case_c_risk_and_leverage_tie():
    q = Quote(4.79, 4.80, NOW, "s")
    d = evaluate(cand(4.80, 4.50), inputs(adv20_dollar=30e6, trailing_15m_volume=200_000,
                                          gross_exposure=4_600, quote=q), CFG)
    caps = {r.rule: r.size_cap for r in d.results if r.size_cap is not None}
    assert caps["risk_per_trade"] == caps["leverage_gate"] == 83


def test_rm17_case_e_below_minimum():
    q = Quote(1.04, 1.05, NOW, "s")
    d = evaluate(cand(1.05, 1.03), inputs(adv20_dollar=2.1e6, trailing_15m_volume=400, quote=q),
                 CFG)
    assert not d.allow
    assert "size_below_minimum" in d.reasons
    assert d.binding == "participation_recent"


def test_rm18_19_leverage_gate():
    assert "leverage_gate" in rejected_by(cand(), inputs(gross_exposure=4_700))
    d = evaluate(cand(), inputs(gross_exposure=4_400), CFG)
    assert d.allow and d.size == 200
    assert {r.rule: r.size_cap for r in d.results}["leverage_gate"] == 240


def test_rm21_stop_sanity():
    assert "stop_sanity" in rejected_by(cand(2.50, 2.50), inputs())
    assert "stop_sanity" in rejected_by(cand(2.50, 2.27), inputs())  # 9.2 percent
    assert "stop_sanity" in rejected_by(cand(2.50, 2.49), inputs())  # one tick


def test_rm22_price_band():
    q = Quote(5.00, 5.01, NOW, "s")
    assert "price_band" in rejected_by(cand(5.01, 4.90), inputs(quote=q))
    assert "price_band" in rejected_by(cand(0.99, 0.90), inputs())
    for limit in (1.00, 5.00):
        assert "price_band" not in rejected_by(cand(limit, limit - 0.05), inputs())


def test_rm25_all_reasons_are_reported():
    got = rejected_by(cand(), inputs(quote=Quote(2.00, 2.04, NOW, "s"), open_positions=3))
    assert {"spread_gate", "max_concurrent"} <= got


def test_missing_adv_rejects():
    assert "participation_adv" in rejected_by(cand(), inputs(adv20_dollar=None))


@pytest.mark.parametrize("field,value", [("risk_per_trade_pct", 5.0),
                                         ("max_gross_exposure_pct", 150)])
def test_rm27_28_config_ranges(field, value):
    with pytest.raises(ValidationError):
        RiskConfig(**{field: value})


def test_rm29_determinism():
    a = evaluate(cand(), inputs(), CFG)
    b = evaluate(cand(), replace(inputs()), CFG)
    assert a == b
