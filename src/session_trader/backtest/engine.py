"""Replay loop (backtester.md section 1).

For each session, for each minute ``T`` with at least one bar, in order:

1. the broker evaluates resting orders against each symbol's bar at ``T``;
2. the clock advances to ``T + 1 minute``, when that bar is complete;
3. the strategy sees each symbol that printed a bar at ``T`` (``on_bar``);
4. open positions are checked for exits: FLATTENING from ``flatten_at``,
   the max hold time, then the strategy's ``exit_rule``; otherwise the
   strategy may raise the stop (``trail_stop``);
5. while inside the entry window, candidates are filtered and ranked
   (signal-engine.md section 5), run through the risk chain and submitted.

Orders placed in step 4 or 5 are first evaluated against the bar at
``T + 1``. Any quantity still open after the last bar of the session is
closed at the bid around the last close and marked ``eod_forced``.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from session_trader.backtest.broker import BacktestBroker, Fill
from session_trader.backtest.config import BacktestConfig
from session_trader.backtest.context import BAR, MarketContext
from session_trader.backtest.data import ET, MarketData
from session_trader.backtest.fees import FeeSchedule
from session_trader.backtest.risk import RiskInputs, evaluate
from session_trader.backtest.spread import SpreadModel
from session_trader.backtest.strategy import (
    Candidate,
    OpenPosition,
    Strategy,
    make_strategy,
)
from session_trader.backtest.trend import TrendOracle


@dataclass
class Position:
    pid: int
    symbol: str
    candidate: Candidate
    day: date
    entry_qty: int = 0
    entry_cost: float = 0.0
    exit_qty: int = 0
    exit_proceeds: float = 0.0
    fees: float = 0.0
    opened_at: datetime | None = None
    closed_at: datetime | None = None
    exit_reason: str | None = None
    stop: float | None = None  # the live stop; R is measured from the initial one
    spread_sources: set[str] = field(default_factory=set)

    @property
    def open_qty(self) -> int:
        return self.entry_qty - self.exit_qty

    @property
    def avg_entry(self) -> float:
        return self.entry_cost / self.entry_qty if self.entry_qty else 0.0

    @property
    def avg_exit(self) -> float:
        return self.exit_proceeds / self.exit_qty if self.exit_qty else 0.0

    @property
    def gross_pnl(self) -> float:
        return self.exit_proceeds - self.avg_entry * self.exit_qty

    @property
    def net_pnl(self) -> float:
        return self.gross_pnl - self.fees

    @property
    def risk_dollars(self) -> float:
        return self.entry_qty * (self.avg_entry - self.candidate.stop_price)

    @property
    def r_multiple(self) -> float | None:
        r = self.risk_dollars
        return self.net_pnl / r if r > 0 else None

    def view(self) -> OpenPosition:
        assert self.opened_at is not None
        stop = self.candidate.stop_price if self.stop is None else self.stop
        return OpenPosition(self.symbol, self.open_qty, self.avg_entry,
                            stop, self.opened_at, self.candidate)

    def row(self) -> dict:
        c = self.candidate
        return {
            "position_id": self.pid,
            "day": self.day,
            "symbol": self.symbol,
            "strategy": c.strategy,
            "params_hash": c.params_hash,
            "signal_ts": c.ts,
            "opened_at": self.opened_at,
            "closed_at": self.closed_at,
            "hold_min": (self.closed_at - self.opened_at).total_seconds() / 60
            if self.closed_at and self.opened_at else None,
            "qty": self.entry_qty,
            "reference_price": c.reference_price,
            "limit_price": c.limit_price,
            "stop_price": c.stop_price,
            "avg_entry": round(self.avg_entry, 4),
            "avg_exit": round(self.avg_exit, 4),
            "entry_slippage_pct": (self.avg_entry / c.reference_price - 1) * 100,
            "gross_pnl": round(self.gross_pnl, 4),
            "fees": round(self.fees, 4),
            "net_pnl": round(self.net_pnl, 4),
            "r_multiple": self.r_multiple,
            "exit_reason": self.exit_reason,
            "spread_sources": ",".join(sorted(self.spread_sources)),
        }


@dataclass
class BacktestResult:
    config: BacktestConfig
    trades: list[dict]
    fills: list[Fill]
    equity_curve: list[tuple[date, float]]
    funnel: Counter
    rejections: Counter
    spread_sources: Counter
    manifest: dict


class _Runner:
    """Holds the state of one run; ``run_backtest`` is the entry point."""

    def __init__(self, cfg: BacktestConfig, data: MarketData, fees: FeeSchedule | None,
                 strategy: Strategy | None, trend: TrendOracle | None = None):
        self.cfg = cfg
        self.data = data
        self.ex = cfg.execution
        self.spread = SpreadModel(cfg.spread, self.ex.tick)
        self.broker = BacktestBroker(self.ex, self.spread, fees or FeeSchedule.default())
        self.strat: Strategy = strategy or make_strategy(cfg.strategy, trend)
        self.symbols = {s.upper() for s in cfg.symbols}
        self.equity = cfg.starting_equity
        self.start_of_week = self.equity
        self.start_of_day = self.equity
        self.week_key: tuple[int, int] | None = None
        self.week_realized = 0.0
        self.day_realized = 0.0
        self.closed_today: list[bool] = []
        self.last_exit: dict[str, datetime] = {}
        self.positions: dict[int, Position] = {}
        self.curve: list[tuple[date, float]] = []
        self.trades: list[dict] = []
        self.fills: list[Fill] = []
        self.funnel: Counter = Counter()
        self.rejections: Counter = Counter()
        self.sources: Counter = Counter()
        self.days_run: list[date] = []

    # bookkeeping -------------------------------------------------------------
    def apply(self, f: Fill) -> None:
        self.fills.append(f)
        self.sources[f.spread_source] += 1
        p = self.positions[f.position_id]
        p.fees += f.fees
        p.spread_sources.add(f.spread_source)
        if f.side == "buy":
            p.entry_qty += f.qty
            p.entry_cost += f.qty * f.price
            if p.opened_at is None:
                p.opened_at = f.ts
                self.funnel["entries_filled"] += 1
                if p.candidate.target_price is not None:
                    self.broker.set_target(p.pid, p.symbol, p.candidate.target_price, f.ts + BAR)
            return
        p.exit_qty += f.qty
        p.exit_proceeds += f.qty * f.price
        if f.kind == "stop":
            p.exit_reason = "trail_stop" if p.stop is not None else "stop"
        elif f.kind == "target":
            p.exit_reason = "target"
        if p.open_qty == 0:
            self.close_position(p, f.ts + BAR)

    def close_position(self, p: Position, at: datetime) -> None:
        p.closed_at = at
        self.equity += p.net_pnl
        self.day_realized += p.net_pnl
        self.week_realized += p.net_pnl
        self.closed_today.append(p.net_pnl > 0)
        self.last_exit[p.symbol] = at
        self.strat.on_position_closed(p.view())
        self.trades.append(p.row())
        del self.positions[p.pid]

    # one session -------------------------------------------------------------
    def run_day(self, day: date) -> None:
        cfg, ex, broker = self.cfg, self.ex, self.broker
        sessions = {k: v for k, v in self.data.sessions[day].items() if k in self.symbols}
        if not sessions:
            return
        self.days_run.append(day)
        if day.isocalendar()[:2] != self.week_key:
            self.week_key = day.isocalendar()[:2]
            self.start_of_week = self.equity
            self.week_realized = 0.0
        self.start_of_day = self.equity
        self.day_realized = 0.0
        self.closed_today = []
        self.last_exit = {}
        positions = self.positions
        ctx = MarketContext(day, sessions, self.spread, self.data.adv20)
        minutes = sorted({ts for s in sessions.values() for ts in s.ts})

        for ts in minutes:
            # 1. fills against the bar at ts
            printed = []
            for sym, s in sessions.items():
                i = s.index_at(ts)
                if i is None:
                    broker.age_entries(sym, ts)
                    continue
                printed.append(sym)
                for f in broker.process_bar(s, i, day):
                    self.apply(f)
            for pid, p in list(positions.items()):
                if p.entry_qty == 0 and pid not in broker.entries:
                    self.funnel["entries_unfilled"] += 1
                    del positions[pid]

            # 2. clock
            now = ts + BAR
            ctx.advance(now)
            et = now.astimezone(ET).time()
            flattening = et >= ex.flatten_at

            # 3. strategy
            candidates: list[Candidate] = []
            for sym in sorted(printed):
                ctx.symbol = sym
                candidates += self.strat.on_bar(ctx)
            ctx.symbol = None
            self.funnel["candidates"] += len(candidates)

            # 4. exits
            self.check_exits(ctx, now, flattening)
            if flattening:
                for pid in list(broker.exits):
                    broker.escalate_flatten(pid)
                broker.cancel_entries()
                for pid, p in list(positions.items()):
                    if p.entry_qty == 0:
                        del positions[pid]
                continue

            # 5. entries
            lo, hi = cfg.risk.entry_window
            if not (lo <= et <= hi):
                self.funnel["outside_entry_window"] += len(candidates)
                continue
            self.enter(ctx, now, candidates)

        # end of session
        broker.cancel_entries()
        for p in list(positions.values()):
            if p.open_qty <= 0:
                del positions[p.pid]
                continue
            s = sessions[p.symbol]
            bid, _, src = self.spread.quote(p.symbol, s.close[-1], s.ts[-1].astimezone(ET).time())
            f = broker.force_close(p.pid, p.symbol, s.ts[-1], bid, day, src)
            if f is not None:
                p.exit_reason = "eod_forced"
                self.funnel["eod_forced"] += 1
                self.apply(f)
        self.curve.append((day, self.equity))

    def check_exits(self, ctx: MarketContext, now: datetime, flattening: bool) -> None:
        for p in list(self.positions.values()):
            if p.open_qty <= 0 or p.pid in self.broker.exits or p.opened_at is None:
                continue
            q = ctx.quote(p.symbol)
            if q is None:
                continue
            reason = None
            if flattening:
                reason = "flatten"
            elif now - p.opened_at >= timedelta(minutes=self.ex.max_hold_min):
                reason = "max_hold"
            else:
                sig = self.strat.exit_rule(p.view(), ctx)
                reason = f"exit_rule:{sig.reason}" if sig else None
            if reason:
                p.exit_reason = reason
                self.broker.submit_exit(p.pid, p.symbol, q.bid, now, flatten=flattening)
                continue
            new = self.strat.trail_stop(p.view(), ctx)
            if new is not None and self.broker.raise_stop(p.pid, new):
                p.stop = self.broker.stops[p.pid].stop

    def enter(self, ctx: MarketContext, now: datetime, candidates: list[Candidate]) -> None:
        cfg, positions, funnel = self.cfg, self.positions, self.funnel
        busy = {p.symbol for p in positions.values()}
        ranked = []
        for c in candidates:
            if c.expected_edge_pct <= 0:
                funnel["dropped_edge"] += 1
            elif c.symbol in busy:
                funnel["dropped_in_position"] += 1
            elif c.symbol in self.last_exit and now - self.last_exit[c.symbol] < timedelta(
                minutes=cfg.risk.reentry_cooldown_min
            ):
                funnel["dropped_cooldown"] += 1
            else:
                ranked.append(c)
        ranked.sort(key=lambda c: (-c.expected_edge_pct * c.confidence, c.symbol))
        n_live = len(positions)
        room = max(0, cfg.risk.max_open_positions - n_live)
        funnel["not_ranked"] += max(0, len(ranked) - room)
        for c in ranked[:room]:
            d = evaluate(c, self.risk_inputs(ctx, now, c.symbol), cfg.risk)
            if not d.allow:
                funnel["risk_rejected"] += 1
                for r in d.reasons:
                    self.rejections[r] += 1
                continue
            funnel["entries_submitted"] += 1
            pid = self.broker.new_position_id()
            positions[pid] = Position(pid, c.symbol, c, ctx.day)
            self.broker.submit_entry(pid, c.symbol, d.size, c.limit_price, c.stop_price, now)

    def risk_inputs(self, ctx: MarketContext, now: datetime, symbol: str) -> RiskInputs:
        positions = self.positions.values()
        marks: dict[str, float] = {}
        for p in positions:
            b = ctx.bars(p.symbol, 1)
            marks[p.symbol] = b[0].close if b else p.avg_entry
        unreal = sum(p.open_qty * (marks[p.symbol] - p.avg_entry) for p in positions)
        gross = sum(p.open_qty * marks[p.symbol] for p in positions)
        q = ctx.quote(symbol)
        return RiskInputs(
            now_et=ctx.now_et(),
            equity=self.equity,
            start_of_day_equity=self.start_of_day,
            start_of_week_equity=self.start_of_week,
            day_pnl=self.day_realized + unreal,
            week_pnl=self.week_realized + unreal,
            gross_exposure=gross,
            pending_notional=sum(o.qty * o.limit for o in self.broker.entries.values()),
            open_positions=sum(1 for p in positions if p.entry_qty > 0),
            pending_entries=sum(1 for p in positions if p.entry_qty == 0),
            symbol_busy=symbol in {p.symbol for p in positions},
            last_exit_age=now - self.last_exit[symbol] if symbol in self.last_exit else None,
            closed_today=tuple(self.closed_today),
            quote=q,
            quote_age=now - q.ts if q else None,
            adv20_dollar=ctx.adv20(symbol),
            trailing_15m_volume=ctx.trailing_volume(symbol, 15),
            halted=ctx.is_halted(symbol),
            last_halt_age=ctx.last_halt_age(symbol),
        )

    def result(self) -> BacktestResult:
        cfg = self.cfg
        manifest = {
            "symbols": sorted(self.symbols),
            "start": cfg.start.isoformat(),
            "end": cfg.end.isoformat(),
            "sessions": [d.isoformat() for d in self.days_run],
            "vendor": cfg.vendor,
            "adjustment": "raw, intraday only",
        }
        return BacktestResult(cfg, self.trades, self.fills, self.curve, self.funnel,
                              self.rejections, self.sources, manifest)


def run_backtest(
    cfg: BacktestConfig,
    data: MarketData,
    fees: FeeSchedule | None = None,
    strategy: Strategy | None = None,
    trend: TrendOracle | None = None,
) -> BacktestResult:
    """Replay ``data`` through the strategy, risk chain and broker. ``trend``
    feeds the hourly and weekly structure filters of ``breakout_retest``."""
    r = _Runner(cfg, data, fees, strategy, trend)
    for day in data.days:
        r.run_day(day)
    return r.result()
