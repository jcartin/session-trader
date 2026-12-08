"""Backtest configuration. Every default here is cited by a document:

- ``RiskConfig``: docs/risk-manager.md sections 2.1 and 6 (names, defaults and
  allowed ranges of ``risk.yaml``), plus ``entry_max_slippage_pct`` from
  docs/execution.md section 3.
- ``ExecConfig``: docs/backtester.md section 2 and docs/execution.md sections 3
  and 4.
- ``SpreadConfig``: docs/backtester.md section 4.

The values are loaded into the backtest, not read from ``config/``: the
operator-owned YAML does not exist yet, and a run records the full config and
its hash instead.
"""

from __future__ import annotations

import hashlib
from datetime import date, time

from pydantic import BaseModel, ConfigDict, Field, model_validator

from session_trader.signals.breakout_retest import BreakoutRetestParams
from session_trader.signals.swing_trendline import SwingTrendlineParams


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def config_hash(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:16]


class RiskConfig(_Frozen):
    """Entry rule parameters. Ranges are code, not config (risk-manager.md 6)."""

    risk_per_trade_pct: float = Field(0.5, ge=0.1, le=1.0)
    max_position_pct_equity: float = Field(10.0, ge=1, le=25)
    max_open_positions: int = Field(3, ge=1, le=5)
    daily_loss_pct: float = Field(1.5, ge=0.5, le=3.0)
    weekly_loss_pct: float = Field(4.0, ge=1.0, le=8.0)
    max_consecutive_losses: int = Field(3, ge=2, le=5)
    max_spread_pct: float = Field(1.5, ge=0.5, le=3.0)
    max_quote_age_s: int = Field(5, ge=1, le=60)
    max_adv_participation_pct: float = Field(0.5, ge=0.1, le=1.0)
    max_recent_vol_participation_pct: float = Field(2.0, ge=0.5, le=5.0)
    max_gross_exposure_pct: float = Field(100.0, ge=10, le=100)
    entry_window: tuple[time, time] = (time(9, 45), time(15, 30))
    halt_cooldown_min: int = Field(15, ge=0, le=120)
    reentry_cooldown_min: int = Field(30, ge=0, le=390)
    min_shares: int = Field(10, ge=1, le=1000)
    min_stop_distance_ticks: int = Field(2, ge=1, le=50)
    max_stop_distance_pct: float = Field(8.0, gt=0, le=20)
    price_floor: float = Field(1.00, ge=1.00, le=5.00)
    price_ceiling: float = Field(5.00, ge=1.00, le=5.00)
    entry_max_slippage_pct: float = Field(0.3, ge=0.0, le=2.0)

    @model_validator(mode="after")
    def _window(self) -> RiskConfig:
        if self.entry_window[0] >= self.entry_window[1]:
            raise ValueError("entry_window start must be before its end")
        if self.price_floor >= self.price_ceiling:
            raise ValueError("price_floor must be below price_ceiling")
        return self


class ExecConfig(_Frozen):
    """Fill model and session clock (backtester.md 2, execution.md 3 and 4)."""

    tick: float = 0.01
    participation_rate: float = Field(0.02, gt=0, le=1.0)
    entry_ttl_bars: int = Field(1, ge=1, le=5)  # 45 s TTL, so effectively one bar
    ladder_rungs_per_bar: int = Field(3, ge=1, le=6)  # 20 s steps
    exit_max_slippage_pct: float = Field(1.0, ge=0.1, le=5.0)
    flatten_minutes_left: int = Field(3, ge=0, le=15)
    stop_gap_factor: float = Field(0.5, ge=0.0, le=2.0)
    max_hold_min: int = Field(90, ge=1, le=390)
    flatten_at: time = time(15, 45)
    market_close: time = time(16, 0)


class SpreadConfig(_Frozen):
    """Spread sources 2 and 3 of backtester.md section 4.

    ``symbol_spread_pct`` holds measured median spreads in percent of mid (for
    example from phase 0 Q3). Symbols without one use the price-band prior.
    """

    prior_below_3_pct: float = Field(1.5, gt=0, le=10)
    prior_3_to_5_pct: float = Field(1.0, gt=0, le=10)
    edge_minutes: int = Field(15, ge=0, le=60)
    edge_widen: float = Field(1.5, ge=1.0, le=3.0)
    symbol_spread_pct: dict[str, float] = Field(default_factory=dict)


class BacktestConfig(_Frozen):
    start: date
    end: date
    symbols: tuple[str, ...]
    starting_equity: float = Field(5000.0, gt=0)
    vendor: str = "alpaca"
    seed: int = 0
    # Either strategy's params; ``extra="forbid"`` on both keeps the union unambiguous.
    strategy: SwingTrendlineParams | BreakoutRetestParams = Field(
        default_factory=SwingTrendlineParams
    )
    risk: RiskConfig = Field(default_factory=RiskConfig)
    execution: ExecConfig = Field(default_factory=ExecConfig)
    spread: SpreadConfig = Field(default_factory=SpreadConfig)

    @model_validator(mode="after")
    def _range(self) -> BacktestConfig:
        if self.start > self.end:
            raise ValueError("start must not be after end")
        if not self.symbols:
            raise ValueError("at least one symbol is required")
        return self
