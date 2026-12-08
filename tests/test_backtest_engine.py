"""End-to-end replay on synthetic sessions (backtester.md 1, 10)."""

from datetime import date, time, timedelta

import pytest
from backtest_helpers import synthetic_market, trading_days

from session_trader.backtest.config import BacktestConfig, SpreadConfig
from session_trader.backtest.data import ET
from session_trader.backtest.engine import run_backtest
from session_trader.backtest.report import metrics, write_run

SYMS = ["AAA", "BBB", "CCC"]
DAYS = trading_days(date(2026, 9, 1), 20)


@pytest.fixture(scope="module")
def result():
    data = synthetic_market(SYMS, DAYS)
    cfg = BacktestConfig(
        start=DAYS[10], end=DAYS[-1], symbols=tuple(SYMS),
        spread=SpreadConfig(symbol_spread_pct={s: 0.25 for s in SYMS}),
    )
    return cfg, data, run_backtest(cfg, data)


def test_produces_trades_and_is_deterministic(result):
    cfg, data, r = result
    assert len(r.trades) > 10
    again = run_backtest(cfg, data)
    assert again.trades == r.trades
    assert again.fills == r.fills


def test_every_position_is_flat_by_the_close(result):
    _, _, r = result
    for t in r.trades:
        assert t["closed_at"].astimezone(ET).date() == t["day"]
        assert t["closed_at"].astimezone(ET).time() <= time(16, 0)
        assert t["opened_at"].astimezone(ET).date() == t["day"]


def test_entries_only_inside_the_window_and_after_the_signal(result):
    _, _, r = result
    for t in r.trades:
        sig = t["signal_ts"].astimezone(ET).time()
        assert time(9, 45) <= sig <= time(15, 30)
        assert t["opened_at"] >= t["signal_ts"]  # filled on a bar that opens at or after it


def test_fills_never_on_the_signal_bar(result):
    _, _, r = result
    by_pid = {}
    for f in r.fills:
        by_pid.setdefault(f.position_id, []).append(f)
    for t in r.trades:
        first = by_pid[t["position_id"]][0]
        assert first.side == "buy"
        assert first.ts >= t["signal_ts"]


def test_risk_never_exceeds_half_a_percent(result):
    cfg, _, r = result
    for t in r.trades:
        planned = t["qty"] * (t["limit_price"] - t["stop_price"])
        assert planned <= cfg.starting_equity * 0.005 * 1.1 + 1e-6


def test_concurrency_cap(result):
    _, _, r = result
    events = []
    for t in r.trades:
        events += [(t["opened_at"], 1), (t["closed_at"], -1)]
    live = peak = 0
    for _, d in sorted(events, key=lambda e: (e[0], e[1])):
        live += d
        peak = max(peak, live)
    assert peak <= 3


def test_report_and_run_directory(result, tmp_path):
    _, _, r = result
    d = write_run(r, tmp_path)
    for name in ("config.json", "manifest.json", "trades.csv", "fills.csv", "equity.csv",
                 "report.md"):
        assert (d / name).exists(), name
    text = (d / "report.md").read_text()
    assert "realistic" in text and "Not yet evaluable" in text
    assert write_run(r, tmp_path) == d  # same inputs, same run id
    m = metrics(r)
    assert m["trades"] == len(r.trades)
    assert m["prior_fill_share"] == 0


def test_prior_priced_runs_are_flagged(result, tmp_path):
    cfg, data, _ = result
    cfg = cfg.model_copy(update={"spread": SpreadConfig(prior_below_3_pct=0.25,
                                                        prior_3_to_5_pct=0.25)})
    r = run_backtest(cfg, data)
    assert r.fills and r.spread_sources["prior"] == len(r.fills)
    assert "Spread mostly assumed" in (write_run(r, tmp_path) / "report.md").read_text()


def test_missing_bars_are_not_fabricated():
    data = synthetic_market(["AAA"], DAYS[:3], warm=0)
    day = DAYS[1]
    s = data.sessions[day]["AAA"]
    for k in ("ts", "open", "high", "low", "close", "volume", "flagged"):
        lst = getattr(s, k)
        del lst[100:110]
    cfg = BacktestConfig(start=DAYS[0], end=DAYS[2], symbols=("AAA",),
                         spread=SpreadConfig(symbol_spread_pct={"AAA": 0.25}))
    r = run_backtest(cfg, data)
    gap = {s.ts[99] + timedelta(minutes=k) for k in range(1, 11)}
    assert not any(f.ts in gap for f in r.fills)
