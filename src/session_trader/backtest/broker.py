"""``BacktestBroker``: the realistic fill model on 1-minute bars (backtester.md 2).

Orders placed at the close of bar ``t`` are first evaluated against bar
``t + 1``. Quotes are synthetic (``SpreadModel``), built around the bar's open
for "the next quote" and around its low or high for the bar-only test.

Entry, buy limit ``L``: fill at the ask at the open if that ask is at or below
``L``; otherwise fill at ``L`` only if the ask at the bar's low is at or below
``L`` minus one tick (we are behind the queue at exactly ``L``). At most
``participation_rate`` of the bar's volume, shared by all our orders in the
symbol. The remainder is cancelled after ``entry_ttl_bars``.

Protective stop: triggers when the bar's low is at or below the stop. The
fill is ``ref - gap`` where ``ref = min(open, stop)`` (a bar that opens below
the stop has already gapped through it) and ``gap = max(tick,
stop_gap_factor * (ref - low))``, but never below the low minus one tick. The
stop is evaluated before the exit ladder in each bar, which is the
pessimistic ordering, and stays live during the ladder as the backstop.

Resting target (``set_target``), sell limit ``T`` placed when an entry
fills and first evaluated on the next bar: fill at the bid at the open if
that bid is at or above ``T``; otherwise at ``T`` only if the bid at the
bar's high is at or above ``T`` plus one tick (behind the queue at exactly
``T``). Same participation cap. It is evaluated after the stop (a bar that
reaches both is a stop) and is cancelled when an exit ladder starts or the
stop fills. ``raise_stop`` moves a stop up, never down (trailing).

Exit ladder, sell limit starting at the bid ``B0`` seen at the decision:
``ladder_rungs_per_bar`` rungs per bar, one tick apart, never below
``B0 * (1 - exit_max_slippage_pct)``. Fill at the bid at the open if it is at
or above the current rung; otherwise at the highest rung of the bar that the
bid at the bar's high clears by one tick. Same participation cap. When
flattening, once the ladder is exhausted or ``flatten_minutes_left`` remain, a
marketable limit fills the remainder at the bid at the open (market impact is
added in slice B).

Flagged bars and minutes with no bar produce no fills.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

from session_trader.backtest.config import ExecConfig
from session_trader.backtest.data import ET, SessionBars
from session_trader.backtest.fees import FeeSchedule
from session_trader.backtest.spread import SpreadModel, round_down

Side = Literal["buy", "sell"]
FillKind = Literal["entry", "exit", "stop", "target", "flatten"]


@dataclass(frozen=True, slots=True)
class Fill:
    ts: datetime  # bar open time of the bar that produced the fill
    position_id: int
    symbol: str
    side: Side
    kind: FillKind
    qty: int
    price: float
    fees: float
    spread_source: str


@dataclass(slots=True)
class EntryOrder:
    position_id: int
    symbol: str
    qty: int
    limit: float
    stop: float
    placed_at: datetime
    bars_seen: int = 0


@dataclass(slots=True)
class ExitOrder:
    position_id: int
    symbol: str
    qty: int
    b0: float
    floor: float
    placed_at: datetime
    flatten: bool
    rungs_used: int = 0


@dataclass(slots=True)
class StopOrder:
    position_id: int
    symbol: str
    qty: int
    stop: float


@dataclass
class TargetOrder:
    pid: int
    symbol: str
    price: float
    placed_at: datetime


class BacktestBroker:
    def __init__(self, cfg: ExecConfig, spread: SpreadModel, fees: FeeSchedule):
        self.cfg = cfg
        self.spread = spread
        self.fees = fees
        self.entries: dict[int, EntryOrder] = {}
        self.exits: dict[int, ExitOrder] = {}
        self.stops: dict[int, StopOrder] = {}
        self.targets: dict[int, TargetOrder] = {}
        self._ids = itertools.count(1)

    # order entry -----------------------------------------------------------
    def new_position_id(self) -> int:
        return next(self._ids)

    def submit_entry(self, pid: int, symbol: str, qty: int, limit: float, stop: float,
                     now: datetime) -> None:
        self.entries[pid] = EntryOrder(pid, symbol, qty, limit, stop, now)

    def submit_exit(self, pid: int, symbol: str, b0: float, now: datetime, flatten: bool) -> None:
        stop = self.stops.get(pid)
        if stop is None or stop.qty <= 0 or pid in self.exits:
            return
        floor = round_down(b0 * (1 - self.cfg.exit_max_slippage_pct / 100), self.cfg.tick)
        self.exits[pid] = ExitOrder(pid, symbol, stop.qty, b0, floor, now, flatten)
        self.targets.pop(pid, None)

    def set_target(self, pid: int, symbol: str, price: float, now: datetime) -> None:
        """Rest a sell limit at ``price`` for whatever quantity the stop covers."""
        if pid not in self.exits:
            self.targets.setdefault(pid, TargetOrder(pid, symbol, price, now))

    def raise_stop(self, pid: int, stop: float) -> bool:
        st = self.stops.get(pid)
        if st is None or st.qty <= 0 or stop <= st.stop + 1e-9:
            return False
        st.stop = round_down(stop, self.cfg.tick)
        return True

    def escalate_flatten(self, pid: int) -> None:
        if pid in self.exits:
            self.exits[pid].flatten = True

    def open_qty(self, pid: int) -> int:
        s = self.stops.get(pid)
        return s.qty if s else 0

    def pending_entry(self, symbol: str) -> bool:
        return any(o.symbol == symbol for o in self.entries.values())

    # bar processing --------------------------------------------------------
    def process_bar(self, s: SessionBars, i: int, day: date) -> list[Fill]:
        """Evaluate every resting order in ``s.symbol`` against bar ``i``."""
        cfg = self.cfg
        sym = s.symbol
        ts = s.ts[i]
        fills: list[Fill] = []
        if s.flagged[i]:
            self.age_entries(sym, ts)
            return fills
        o, h, lo = s.open[i], s.high[i], s.low[i]
        et = ts.astimezone(ET).time()
        cap_left = int(s.volume[i] * cfg.participation_rate)
        bid_o, ask_o, src = self.spread.quote(sym, o, et)

        for pid, e in list(self.entries.items()):
            if e.symbol != sym or e.placed_at > ts:
                continue
            qty = min(e.qty, cap_left)
            price = None
            if ask_o <= e.limit + 1e-9:
                price = ask_o
            else:
                _, ask_lo, _ = self.spread.quote(sym, lo, et)
                if ask_lo <= e.limit - cfg.tick + 1e-9:
                    price = e.limit
            if price is not None and qty > 0:
                cap_left -= qty
                fills.append(self._fill(ts, pid, sym, "buy", "entry", qty, price, day, src))
                st = self.stops.setdefault(pid, StopOrder(pid, sym, 0, e.stop))
                st.qty += qty
                e.qty -= qty
            e.bars_seen += 1
            if e.qty <= 0 or e.bars_seen >= cfg.entry_ttl_bars:
                del self.entries[pid]

        for pid, st in list(self.stops.items()):
            if st.symbol != sym or st.qty <= 0 or lo > st.stop + 1e-9:
                continue
            ref = min(o, st.stop)
            gap = max(cfg.tick, cfg.stop_gap_factor * (ref - lo))
            price = max(ref - gap, lo - cfg.tick)
            price = max(round_down(price, cfg.tick), cfg.tick)
            fills.append(self._fill(ts, pid, sym, "sell", "stop", st.qty, price, day, src))
            st.qty = 0
            self.exits.pop(pid, None)
            self.targets.pop(pid, None)

        bid_hi = None
        for pid, tg in list(self.targets.items()):
            if tg.symbol != sym or tg.placed_at > ts:
                continue
            st = self.stops.get(pid)
            if st is None or st.qty <= 0:
                del self.targets[pid]
                continue
            price = None
            if bid_o >= tg.price - 1e-9:
                price = bid_o
            else:
                if bid_hi is None:
                    bid_hi, _, _ = self.spread.quote(sym, h, et)
                if bid_hi >= tg.price + cfg.tick - 1e-9:
                    price = tg.price
            qty = min(st.qty, cap_left)
            if price is not None and qty > 0:
                cap_left -= qty
                st.qty -= qty
                if st.qty <= 0:
                    del self.targets[pid]
                fills.append(self._fill(ts, pid, sym, "sell", "target", qty, price, day, src))

        minutes_left = _minutes_between(et, cfg.market_close)
        for pid, x in list(self.exits.items()):
            if x.symbol != sym or x.placed_at > ts:
                continue
            st = self.stops[pid]
            x.qty = st.qty
            if x.qty <= 0:
                del self.exits[pid]
                continue
            rungs = [
                max(x.floor, round(x.b0 - cfg.tick * (x.rungs_used + j), 10))
                for j in range(cfg.ladder_rungs_per_bar)
            ]
            exhausted = rungs[0] <= x.floor + 1e-9
            x.rungs_used += cfg.ladder_rungs_per_bar
            if x.flatten and (exhausted or minutes_left <= cfg.flatten_minutes_left):
                fills.append(self._fill(ts, pid, sym, "sell", "flatten", x.qty, bid_o, day, src))
                st.qty = 0
                del self.exits[pid]
                continue
            price = None
            if bid_o >= rungs[0] - 1e-9:
                price = bid_o
            else:
                bid_hi, _, _ = self.spread.quote(sym, h, et)
                for r in rungs:
                    if bid_hi >= r + cfg.tick - 1e-9:
                        price = r
                        break
            qty = min(x.qty, cap_left)
            if price is not None and qty > 0:
                cap_left -= qty
                fills.append(self._fill(ts, pid, sym, "sell", "exit", qty, price, day, src))
                st.qty -= qty
                x.qty -= qty
                if x.qty <= 0:
                    del self.exits[pid]
        return fills

    def force_close(self, pid: int, symbol: str, ts: datetime, price: float, day: date,
                    source: str) -> Fill | None:
        """Close whatever is left at ``price`` (end of session)."""
        st = self.stops.get(pid)
        self.exits.pop(pid, None)
        self.targets.pop(pid, None)
        if st is None or st.qty <= 0:
            return None
        f = self._fill(ts, pid, symbol, "sell", "flatten", st.qty, price, day, source)
        st.qty = 0
        return f

    def cancel_entries(self) -> None:
        self.entries.clear()

    def age_entries(self, sym: str, ts: datetime) -> None:
        """A minute with no usable bar still uses up an entry's time in force."""
        for pid, e in list(self.entries.items()):
            if e.symbol == sym and e.placed_at <= ts:
                e.bars_seen += 1
                if e.bars_seen >= self.cfg.entry_ttl_bars:
                    del self.entries[pid]

    def _fill(self, ts: datetime, pid: int, sym: str, side: Side, kind: FillKind, qty: int,
              price: float, day: date, src: str) -> Fill:
        price = round(price, 4)
        return Fill(ts, pid, sym, side, kind, qty, price, self.fees.fees(side, qty, price, day), src)


def _minutes_between(a: time, b: time) -> int:
    return (b.hour * 60 + b.minute) - (a.hour * 60 + a.minute)
