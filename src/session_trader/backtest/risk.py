"""Entry rule chain and sizing (risk-manager.md sections 2 and 3).

Every rule is a pure function of ``(Candidate, RiskInputs, RiskConfig)`` and
the chain runs every rule, so a rejection carries all its reasons. Rules not
implemented here, because the backtest cannot exercise them yet:
``session_state`` (the engine only offers candidates while ACTIVE),
``symbol_tradable`` (needs the asset table; slice B builds the point-in-time
universe), ``settled_cash_gate`` (margin mode only) and the ownership cap.
``slippage_gate`` comes from execution.md section 3.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from session_trader.backtest.config import RiskConfig
from session_trader.backtest.context import Quote
from session_trader.backtest.strategy import Candidate

TICK = 0.01
EPS = 1e-9


@dataclass(frozen=True, slots=True)
class RiskInputs:
    now_et: datetime
    equity: float
    start_of_day_equity: float
    start_of_week_equity: float
    day_pnl: float
    week_pnl: float
    gross_exposure: float
    pending_notional: float
    open_positions: int
    pending_entries: int
    symbol_busy: bool  # long the symbol or an entry pending
    last_exit_age: timedelta | None
    closed_today: tuple[bool, ...]  # True for a winner, oldest first
    quote: Quote | None
    quote_age: timedelta | None
    adv20_dollar: float | None
    trailing_15m_volume: int
    halted: bool = False
    last_halt_age: timedelta | None = None


@dataclass(frozen=True, slots=True)
class RuleResult:
    rule: str
    allow: bool
    reason: str
    inputs: dict[str, Any] = field(default_factory=dict)
    size_cap: int | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    allow: bool
    size: int
    results: tuple[RuleResult, ...]
    binding: str | None

    @property
    def reasons(self) -> list[str]:
        return [r.rule for r in self.results if not r.allow]


def _ok(rule: str, **inputs: Any) -> RuleResult:
    return RuleResult(rule, True, "ok", inputs)


def _no(rule: str, reason: str, **inputs: Any) -> RuleResult:
    return RuleResult(rule, False, reason, inputs)


def time_gate(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    t = s.now_et.timetz().replace(tzinfo=None)
    lo, hi = cfg.entry_window
    if t < lo:
        return _no("time_gate", "before_entry_window", now=str(t))
    if t > hi:
        return _no("time_gate", "after_entry_cutoff", now=str(t))
    return _ok("time_gate", now=str(t))


def halt_gate(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    if s.halted:
        return _no("halt_gate", "halted")
    if s.last_halt_age is not None and s.last_halt_age < timedelta(minutes=cfg.halt_cooldown_min):
        return _no("halt_gate", "halt_cooldown", age_s=s.last_halt_age.total_seconds())
    return _ok("halt_gate")


def spread_gate(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    q = s.quote
    if q is None or s.quote_age is None or s.quote_age > timedelta(seconds=cfg.max_quote_age_s):
        return _no("spread_gate", "stale_quote")
    pct = q.spread_pct
    if pct > cfg.max_spread_pct + EPS:
        return _no("spread_gate", "spread_too_wide", spread_pct=pct)
    return _ok("spread_gate", spread_pct=pct)


def slippage_gate(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    q = s.quote
    budget = c.reference_price * (1 + cfg.entry_max_slippage_pct / 100)
    if q is None:
        return _no("slippage_gate", "no_quote")
    if q.ask > budget + EPS:
        return _no("slippage_gate", "ask_above_budget", ask=q.ask, budget=budget)
    return _ok("slippage_gate", ask=q.ask, budget=budget)


def max_concurrent(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    n = s.open_positions + s.pending_entries
    if n >= cfg.max_open_positions:
        return _no("max_concurrent", "max_open_positions", open_and_pending=n)
    return _ok("max_concurrent", open_and_pending=n)


def symbol_cooldown(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    age = s.last_exit_age
    if age is not None and age < timedelta(minutes=cfg.reentry_cooldown_min):
        return _no("symbol_cooldown", "reentry_cooldown", age_s=age.total_seconds())
    return _ok("symbol_cooldown")


def one_position_per_symbol(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    if s.symbol_busy:
        return _no("one_position_per_symbol", "already_long_or_pending")
    return _ok("one_position_per_symbol")


def daily_loss_limit(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    limit = -s.start_of_day_equity * cfg.daily_loss_pct / 100
    if s.day_pnl <= limit + EPS:
        return _no("daily_loss_limit", "daily_loss_limit", day_pnl=s.day_pnl, limit=limit)
    return _ok("daily_loss_limit", day_pnl=s.day_pnl, limit=limit)


def weekly_loss_limit(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    limit = -s.start_of_week_equity * cfg.weekly_loss_pct / 100
    if s.week_pnl <= limit + EPS:
        return _no("weekly_loss_limit", "weekly_loss_limit", week_pnl=s.week_pnl, limit=limit)
    return _ok("weekly_loss_limit", week_pnl=s.week_pnl, limit=limit)


def consecutive_loss_brake(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    n = cfg.max_consecutive_losses
    last = s.closed_today[-n:]
    if len(last) == n and not any(last):
        return _no("consecutive_loss_brake", "consecutive_losses", n=n)
    return _ok("consecutive_loss_brake")


def stop_sanity(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    dist_ticks = round((c.limit_price - c.stop_price) / TICK)
    if c.stop_price >= c.limit_price:
        return _no("stop_sanity", "stop_at_or_above_entry")
    if dist_ticks < cfg.min_stop_distance_ticks:
        return _no("stop_sanity", "stop_too_close", ticks=dist_ticks)
    if (c.limit_price - c.stop_price) / c.limit_price * 100 > cfg.max_stop_distance_pct + EPS:
        return _no("stop_sanity", "stop_too_far")
    return _ok("stop_sanity", ticks=dist_ticks)


def price_band(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> RuleResult:
    if not (cfg.price_floor - EPS <= c.limit_price <= cfg.price_ceiling + EPS):
        return _no("price_band", "outside_price_band", limit=c.limit_price)
    return _ok("price_band", limit=c.limit_price)


def _floor(x: float) -> int:
    return max(0, math.floor(x + EPS))


def sizing_rules(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> list[RuleResult]:
    """Rules 12 to 16: each returns a size cap (risk-manager.md section 3)."""
    L = c.limit_price
    dist_cents = round((L - c.stop_price) / TICK)
    risk_cents = s.equity * cfg.risk_per_trade_pct  # equity * pct / 100, in cents
    risk_size = _floor(risk_cents / dist_cents) if dist_cents > 0 else 0
    notional_cap = _floor(s.equity * cfg.max_position_pct_equity / 100 / L)
    out = [
        RuleResult("risk_per_trade", True, "ok", {"stop_cents": dist_cents}, risk_size),
        RuleResult("max_notional", True, "ok", {}, notional_cap),
    ]
    if s.adv20_dollar is None:
        out.append(_no("participation_adv", "adv_missing"))
    else:
        cap = _floor(s.adv20_dollar * cfg.max_adv_participation_pct / 100 / L)
        out.append(RuleResult("participation_adv", True, "ok", {"adv20": s.adv20_dollar}, cap))
    recent = _floor(s.trailing_15m_volume * cfg.max_recent_vol_participation_pct / 100)
    out.append(
        RuleResult("participation_recent", True, "ok", {"vol15": s.trailing_15m_volume}, recent)
    )
    # A gate, not only a cap: if the other caps allow more than the exposure
    # room covers, reject (risk-manager.md RM-18 and RM-19).
    room = s.equity * cfg.max_gross_exposure_pct / 100 - s.gross_exposure - s.pending_notional
    lev_cap = _floor(room / L)
    others = min(r.size_cap for r in out if r.size_cap is not None)
    lev_ok = lev_cap >= others
    out.append(
        RuleResult(
            "leverage_gate",
            lev_ok,
            "ok" if lev_ok else "gross_exposure",
            {"room": room},
            lev_cap,
        )
    )
    return out


ENTRY_RULES = (
    time_gate,
    halt_gate,
    spread_gate,
    slippage_gate,
    max_concurrent,
    symbol_cooldown,
    one_position_per_symbol,
    daily_loss_limit,
    weekly_loss_limit,
    consecutive_loss_brake,
)


def evaluate(c: Candidate, s: RiskInputs, cfg: RiskConfig) -> Decision:
    results = [rule(c, s, cfg) for rule in ENTRY_RULES]
    sizing = sizing_rules(c, s, cfg)
    results += sizing
    results += [stop_sanity(c, s, cfg), price_band(c, s, cfg)]
    caps = [(r.size_cap, r.rule) for r in sizing if r.size_cap is not None]
    size, binding = min(caps) if caps else (0, None)
    if all(r.allow for r in results) and size < cfg.min_shares:
        results.append(_no("size_below_minimum", "size_below_minimum", binding=binding))
    allow = all(r.allow for r in results)
    return Decision(allow, size if allow else 0, tuple(results), binding)
