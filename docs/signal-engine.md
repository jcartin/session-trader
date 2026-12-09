# Signal Engine Design

Status: draft v0.8, 2026-12-09
Companion to `design.md` sections 3, 5.3, 5.4 and 5.7; `backtester.md` sections 1 and 2; `data-layer.md` sections 2 and 5.

The signal engine turns market data into ranked trade candidates. It never
creates an order. A `Candidate` is a proposal with its evidence attached; the
risk manager decides whether it becomes an `OrderIntent`. The engine runs
identically in backtest, paper and live because it only ever reads through the
`MarketContext` and only ever writes `Candidate` and `ExitSignal` objects.

---

## 1. Responsibilities and boundaries

The engine owns:

- The `Strategy` protocol and the registry of enabled strategies.
- The `MarketContext` read API, including the look-ahead guard.
- Indicator computation (VWAP, relative volume, opening range, slopes).
- Candidate ranking and conflict resolution across strategies.
- Exit signal generation for open positions.

The engine does not own: sizing, any risk rule, order placement, position
accounting, or the session clock. Those belong to the risk manager, execution
adapter, position manager and session controller respectively.

---

## 2. Strategy protocol

```python
class Strategy(Protocol):
    name: str                       # stable identifier, snake_case, e.g. "orb_delayed"
    version: str                    # semver; bump on any logic change
    params: StrategyParams          # pydantic model, validated at load

    def warmup_bars(self) -> int: ...
    def on_bar(self, ctx: MarketContext) -> list[Candidate]: ...
    def on_quote(self, ctx: MarketContext) -> list[Candidate]: ...   # default: return []
    def exit_rule(self, position: Position, ctx: MarketContext) -> ExitSignal | None: ...
```

Rules for implementations:

- Pure with respect to the context: given the same `ctx` and params, the same
  output. No wall-clock reads, no network, no file I/O, no module-level state.
  Per-symbol internal state (such as an opening range) is allowed only inside
  the strategy instance and must be rebuilt from `ctx` on restart.
- `on_bar` is called once per completed 1-minute bar per watchlist symbol, in
  symbol order, with `ctx.symbol` set. `on_quote` is called on quote updates
  for symbols the strategy has subscribed to via `params.quote_symbols`, and
  is optional; the starter strategies do not use it.
- `exit_rule` is called by the position manager on each bar for each open
  position owned by this strategy. It may return `None` (hold) or an
  `ExitSignal`. The position manager also enforces the max hold time (default
  90 minutes) and the stop, regardless of what `exit_rule` says.
- A strategy that raises is disabled for the rest of the session and an
  `incident` event is journaled. One bad strategy never stops the session.

### 2.1 Parameters

```python
class StrategyParams(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")
    quote_symbols: tuple[str, ...] = ()

    def params_hash(self) -> str:
        return sha256(self.model_dump_json(sort_keys=True)).hexdigest()[:16]
```

Each strategy subclasses `StrategyParams` with typed fields, defaults and
`Field(ge=..., le=...)` ranges. `strategies.yaml` holds one entry per enabled
strategy: name, version, params. Loading fails on unknown fields, out-of-range
values or a version string that does not match the code. The tuple
`(name, version, params_hash)` is stamped on every `Candidate` and is what the
journal and reports group by.

---

## 3. MarketContext API

`MarketContext` is the only read path to market data. One instance per session
is shared by all strategies; `ctx.symbol` is set before each call.

| Method | Returns | Notes |
|---|---|---|
| `now()` | aware datetime (UTC) | The current clock. In backtest this is the replay clock, never the wall clock. |
| `now_et()` | aware datetime (ET) | Convenience for time-of-day rules. |
| `bars(symbol, n, include_flagged=False)` | last `n` completed 1-minute bars, oldest first | Excludes bars whose quality bitmask is non-zero unless asked. Never includes the bar currently forming. |
| `daily(symbol, n)` | last `n` completed daily bars | Prior sessions only; today's partial day is never present. |
| `quote(symbol)` | `Quote(bid, ask, bid_size, ask_size, ts)` or `None` | `None` if no quote within `stale_quote_seconds` (default 60). |
| `spread_pct(symbol)` | float or `None` | `(ask - bid) / mid`. |
| `vwap(symbol)` | float or `None` | Session VWAP from 09:30 over unflagged bars (section 6). |
| `rel_volume(symbol, minutes)` | float or `None` | Volume in the trailing window divided by the 20-session average volume for the same clock window. |
| `opening_range(symbol, minutes)` | `(high, low, volume)` or `None` | `None` until `minutes` after 09:30. |
| `slope(symbol, minutes)` | float or `None` | Least-squares slope of closes over the window, as a fraction of the first close per minute. |
| `index_return(symbol, minutes)` | float or `None` | Same as a stock; used for the small-cap proxy (default `IWM`). |
| `is_halted(symbol)` | bool | |
| `last_halt_age(symbol)` | timedelta or `None` | |
| `staleness(symbol)` | timedelta | Time since the last bar. |
| `flagged_count(symbol, n)` | int | Flagged bars dropped from the last `n`, for the input snapshot. |
| `reference(symbol)` | `ReferenceDaily` row for the prior session | adv20_dollar, spread_pct_est, halt_count_10d, float_shares, pump_score. |

### 3.1 Look-ahead guard

Every method takes its time bound from `now()`. Internally, `bars` is a
slice of a per-symbol array indexed by bar timestamp with an upper bound of
`now() - 1 minute` (a bar whose open time is `now() - 1 minute` has just
completed). A request with an explicit timestamp past `now()` raises
`LookAheadError`. In backtest the replayer advances `now()` only after all
events at the prior timestamp have been delivered. The guard is tested, not
assumed (section 9).

### 3.2 Warm-up

A strategy declares `warmup_bars()`. The engine does not call `on_bar` for a
symbol until that many unflagged bars exist for the session, except that
`daily()` is available from the first bar because it reads prior sessions.
Indicators return `None` rather than a partial value when their window is not
full, and strategies must treat `None` as "no signal".

---

## 4. Candidate schema

```python
class Candidate(BaseModel, frozen=True):
    candidate_id: UUID               # new per emission; correlates journal rows
    session_id: UUID
    ts: datetime                     # ctx.now() at emission
    symbol: str
    side: Literal["long"]            # v1 is long only
    strategy: str
    strategy_version: str
    params_hash: str
    reference_price: float           # last trade or mid the signal was computed against
    limit_price: float               # suggested entry limit; risk manager may lower, never raise
    stop_price: float                # initial protective stop; placed broker-side after fill
    target_price: float | None       # None for strategies that exit by rule only
    confidence: float                # 0 to 1, strategy-specific calibration (section 5)
    expected_hold: timedelta         # informs the position manager, not a hard limit
    expected_edge_pct: float         # (target - limit) / limit minus spread_pct, or a strategy estimate
    spread_pct: float | None
    inputs: dict[str, Any]           # the input snapshot (4.1)
    notes: str                       # one line, human readable, for the advisory card
```

Field purposes:

- `reference_price`, `limit_price`, `stop_price`, `target_price` are what the
  risk manager sizes against and what the advisory card shows. The risk
  manager computes shares from `(limit_price - stop_price)` and the max risk
  per trade; the strategy never sizes.
- `confidence` is a ranking signal, not a probability claim. Each strategy
  documents its own mapping (section 5). Reports calibrate it after the fact:
  win rate by confidence decile.
- `expected_edge_pct` is what makes candidates comparable across strategies.
  It must already subtract the current spread. A candidate with
  `expected_edge_pct <= 0` is dropped by the engine before ranking.
- `inputs` is the complete snapshot (4.1).

### 4.1 Input snapshot

The snapshot is what makes a decision reproducible from the journal alone. It
contains every value the strategy read, not a description of them:

```json
{
  "bars": [{"ts": "...", "o": 2.31, "h": 2.35, "l": 2.30, "c": 2.34, "v": 18200}, "... n bars"],
  "quote": {"bid": 2.33, "ask": 2.35, "bid_size": 1200, "ask_size": 800, "ts": "..."},
  "indicators": {"vwap": 2.312, "rel_volume_5m": 3.4, "opening_range": [2.40, 2.21, 410000]},
  "index": {"symbol": "IWM", "return_15m": 0.0021},
  "reference": {"adv20_dollar": 4100000, "spread_pct_est": 0.011, "halt_count_10d": 0, "pump_score": 0.12},
  "flagged_dropped": 0,
  "staleness_s": 4
}
```

The engine assembles the snapshot by recording every `ctx` call made during
`on_bar`, so a strategy cannot forget to include an input. Snapshot size is
bounded by `warmup_bars()`; 60 bars is about 6 KB.

---

## 5. Ranking and conflict resolution

After every bar, the engine collects candidates from all strategies and
resolves them before handing the survivors to the risk manager:

1. Drop candidates with `expected_edge_pct <= 0`, a `None` quote, or a
   symbol that is halted or inside the per-symbol cooldown (the engine
   checks cooldown too so the journal shows fewer redundant rejections; the
   risk manager remains the authority).
2. Same symbol from multiple strategies: keep the one with the highest
   `expected_edge_pct * confidence`. Journal the losers as
   `candidate` events with `superseded_by` set, so strategy agreement is
   visible in reports.
3. Rank the remainder by `expected_edge_pct * confidence` descending.
4. Pass at most `max_concurrent_positions - open_positions` candidates to the
   risk manager this bar (default max 3). Lower ranked candidates are
   journaled with `outcome: "not_ranked"`.

The risk manager then applies its rules independently and may reject any of
them. The engine never retries a rejected candidate; the strategy will emit
again on a later bar if the setup persists.

Confidence mapping per strategy (documented here so it is not folklore):

| Strategy | confidence |
|---|---|
| orb_delayed | `clip(rel_volume_15m / 5, 0.2, 1.0)` |
| vwap_reclaim | `clip(reclaim_volume_ratio / 3, 0.2, 1.0)` |
| relvol_momentum | `clip(rel_volume_5m / 8, 0.2, 1.0) * (1 if index_return_15m > 0 else 0)` |
| swing_trendline | `clip(strength / 0.5, 0.2, 1.0)` |

---

## 6. Indicator computation rules

- **Bars that count**: completed, regular-session (09:30 to 15:59 ET open
  times), unflagged bars. Pre-market and after-hours bars are never used in
  v1. A bar with zero volume counts for time but contributes nothing to
  volume-based indicators.
- **VWAP**: `sum(close * volume) / sum(volume)` over session bars since 09:30.
  Vendor VWAP is ignored so backtest and live agree exactly. `None` before
  the third bar.
- **Relative volume** over `m` minutes: trailing `m` bars' volume divided by
  the mean of the same clock window's volume over the prior 20 sessions,
  computed from stored minute bars. Sessions with `sparse_minutes` are
  excluded from the baseline. `None` if fewer than 10 baseline sessions.
- **Opening range**: high, low and summed volume of bars with open times
  09:30 to 09:44 inclusive. `None` until 09:45 or if fewer than 10 of those
  15 bars exist.
- **Slope**: ordinary least squares on closes over the window, divided by the
  first close, so it reads as fraction per minute.
- **Day range so far**: `max(high) - min(low)` over session bars.
- **Ticks**: price increments are $0.01 at or above $1.00. All limit and
  stop prices are rounded to the tick toward the conservative side (limits
  down, stops down for longs).

---

## 7. Starter strategies

These three exist to exercise the machinery end to end. None of them is an
edge claim. The backtester's walk-forward protocol is expected to reject or
heavily reshape all three, and that outcome is a success for phase 1, not a
failure.

### 7.1 `orb_delayed` (opening range breakout, delayed)

Idea: the first 15 minutes set a range; a break above it on strong volume
after 09:45 continues for a while.

| Parameter | Default | Range |
|---|---|---|
| `range_minutes` | 15 | 10 to 30 |
| `min_rel_volume_15m` | 2.0 | 1.0 to 10.0 |
| `breakout_buffer_ticks` | 1 | 0 to 5 |
| `max_range_pct` | 0.08 | 0.02 to 0.20 |
| `target_r` | 1.5 | 0.5 to 4.0 |
| `entry_deadline_et` | 11:30 | 10:00 to 15:00 |

Entry (evaluated on each completed bar): time is at or after 09:45 and before
`entry_deadline_et`; opening range exists and `(high - low) / low <= max_range_pct`;
the bar's close is above `range_high + breakout_buffer_ticks * tick`; the
previous bar's close was at or below `range_high`; `rel_volume_15m >= min_rel_volume_15m`;
no candidate already emitted for this symbol today by this strategy.

Candidate: `reference_price` = bar close; `limit_price` = `min(ask, close * 1.003)`;
`stop_price` = `range_low` rounded down; `target_price` = `limit + target_r * (limit - stop)`;
`expected_hold` = 45 minutes.

Exit rule: target touched (position manager handles via resting order), stop
(broker-side), or close back below `vwap` for two consecutive bars. Max hold
is the position manager's 90 minutes.

### 7.2 `vwap_reclaim`

Idea: a dip below session VWAP that is bought back above it on rising volume
suggests buyers defending the average price.

| Parameter | Default | Range |
|---|---|---|
| `min_dip_bars` | 3 | 2 to 15 |
| `max_dip_pct` | 0.03 | 0.005 to 0.10 |
| `reclaim_volume_ratio_min` | 1.5 | 1.0 to 5.0 |
| `target_day_range_fraction` | 0.5 | 0.2 to 1.0 |
| `stop_buffer_ticks` | 2 | 0 to 10 |

Entry: at least `min_dip_bars` consecutive completed bars closed below VWAP,
the lowest of them no more than `max_dip_pct` below VWAP; the current bar
closes above VWAP; the current bar's volume divided by the mean volume of the
dip bars is at least `reclaim_volume_ratio_min`; time between 09:45 and the
entry cutoff.

Candidate: `reference_price` = close; `limit_price` = `min(ask, close * 1.003)`;
`stop_price` = dip low minus `stop_buffer_ticks`; `target_price` =
`limit + target_day_range_fraction * day_range_so_far`, but at least
`limit + 1.0 * (limit - stop)` so the reward to risk ratio is never below 1;
`expected_hold` = 30 minutes.

Exit rule: two consecutive closes below VWAP after entry.

### 7.3 `relvol_momentum`

Idea: among watchlist names, the one with the most unusual recent volume and a
rising price continues short term, when small caps as a group are rising.

| Parameter | Default | Range |
|---|---|---|
| `rel_volume_minutes` | 5 | 3 to 15 |
| `min_rel_volume` | 4.0 | 2.0 to 20.0 |
| `slope_minutes` | 15 | 5 to 30 |
| `min_slope_per_min` | 0.0005 | 0.0 to 0.005 |
| `index_symbol` | IWM | |
| `index_minutes` | 15 | 5 to 60 |
| `stop_atr_bars` | 10 | 5 to 30 |
| `stop_atr_mult` | 1.5 | 0.5 to 4.0 |
| `target_r` | 1.0 | 0.5 to 3.0 |

Entry: `rel_volume(rel_volume_minutes) >= min_rel_volume`;
`slope(slope_minutes) >= min_slope_per_min`; `index_return(index_symbol, index_minutes) > 0`;
the candidate's close is above VWAP. The strategy emits for every qualifying
symbol; ranking (section 5) picks the strongest, since `confidence` scales
with relative volume.

Candidate: `limit_price` = `min(ask, close * 1.003)`; `stop_price` = close minus
`stop_atr_mult` times the mean true range of the last `stop_atr_bars` bars;
`target_price` = `limit + target_r * (limit - stop)`; `expected_hold` = 20 minutes.

Exit rule: `rel_volume(rel_volume_minutes)` falls below 1.0, or
`index_return(index_symbol, 5) < -0.003`.

### 7.4 What all three share

- Entries require a live quote and `spread_pct <= 0.015`, mirroring the risk
  manager's spread gate so candidates that will be rejected are not emitted.
- `expected_edge_pct = (target - limit) / limit - spread_pct` when a target
  exists; otherwise `0.5 * (limit - stop) / limit - spread_pct`.
- Nothing is emitted while `is_halted` or within 15 minutes of a resume.

### 7.5 `swing_trendline` (swing-structure trendline)

Idea: in an uptrend, price makes higher swing lows. A line through the last
two of them is an adaptive support level; holding above it means the trend is
intact, and the first close below it means it may not be. Trend strength is
the line's slope measured against the stock's own volatility, not the angle
on a chart, which depends on axis scaling.

Status: signal core and chart implemented
(`src/session_trader/signals/swing.py`, `trendline.py`, `swing_trendline.py`;
chart in `src/session_trader/viz/trendline_chart.py`), and wired as a
`Strategy` for the backtester (`src/session_trader/backtest/strategy.py`).
`swing_trendline.run` still walks a session's bars causally and returns
signal marks with no fills or costs; the adapter makes the same decisions
through `entry_decision` and `exit_decision`, reading bars only from
`MarketContext` and finding pivots incrementally with `swing.pivots_at`.
A test drives both over the same bars and requires identical trades.

| Parameter | Default | Range |
|---|---|---|
| `pivot_k` | 3 | 1 to 20 |
| `vol_window` | 30 | 5 to 390 |
| `min_strength` | 0.05 | 0.0 to 5.0 |
| `max_entry_distance_pct` | 0.02 | above 0 to 0.2 |
| `stop_buffer_pct` | 0.003 | 0.0 to 0.05 |
| `bar_minutes` | 1 | divisors of 390 up to 15 |

Defaults are uncalibrated starting points; the backtester sets them.

`bar_minutes` sets the bar length the rules run on; `pivot_k` and
`vol_window` count bars of that length. `run` takes bars of that length as
given. The backtester's adapter builds them from completed 1-minute bars: bar
`k` covers the minutes from `09:30 + k * bar_minutes`, and it completes when
its last minute prints or, if that minute is missing, when a later minute
does. Decisions happen only when a bar completes; fills, stops and the exit
ladder still work on 1-minute bars. Version 0.2.0 adds this parameter; with
the default of 1 the behavior is unchanged.

**Swing pivots.** A swing low at bar `i` has a low strictly below the `pivot_k`
bars before it and at or below the `pivot_k` bars after it (so a run of equal
lows yields one pivot, the first). Swing highs mirror this. A pivot is only
knowable once bar `i + pivot_k` has completed; it carries
`confirmed_at = i + pivot_k` and is invisible to every decision before that bar.
This is the look-ahead guard (section 3.1) for swing structure, and the most
common way a trendline backtest cheats.

**Support line.** Through the last two confirmed swing lows, only if the second
is higher than the first. If the latest pair is not higher lows there is no
line. Resistance lines (last two lower highs) are computed the same way for
later short-side or breakout use; v1 is long only.

**Strength.** `(slope / line_value_at_t) / sigma`, where `slope` is price change
per bar and `sigma` is the sample standard deviation of the last `vol_window`
one-bar log returns. Dimensionless and scale-free: multiplying every price by a
constant leaves it unchanged. `None` until the window is full.

Entry (flat, at the close of bar `t`): a support line exists and is not the
line of the trade just exited; `close > line(t)`;
`(close - line(t)) / line(t) <= max_entry_distance_pct` (no chasing far above
the line); strength `>= min_strength`; `t` is not the last bar.

Stop: the line's second swing low less `stop_buffer_pct`, rounded down to the
tick. Fixed at entry.

Exit, checked in order each bar: `stop` (low at or below the stop; marked at
the lower of the open and the stop), `structure_break` (latest swing lows no
longer higher lows), `close_through` (close below the current support line,
which trails up as new higher lows confirm), `end_of_data`.

When wired as a `Strategy`: `limit_price` = `min(ask, close * 1.003)`;
`stop_price` as above; no fixed target, so `expected_edge_pct` uses the
section 7.4 fallback; `confidence` scales with strength;
`expected_hold` = 30 minutes. The inputs snapshot records both pivots
(`index`, `confirmed_at`, `price`), the line value, strength and `sigma`.

Known risks to test, not assume: on 1-minute bars of $1 to $5 names a
1 to 2 percent spread is comparable to the distance from the line, so the
close-through exit may churn; compare 1-minute and 5-minute bars in the
walk-forward. Sizing comes from the risk manager's per-trade risk (0.5
percent of equity, `design.md` 5.4), not from this strategy.

The chart (`scripts/charts/trendline_chart.py`, `--demo` for synthetic bars or
`--bars` for a Parquet or CSV file, or `--store data --symbol X` for bars fetched into the local store) writes one offline HTML file: candles,
swing pivots, the support line (solid where it was known, dashed where drawn
back to its first pivot), entry and exit marks, the strength panel and a trade
table. It is for the operator only (`design.md` C15).

### 7.6 `breakout_retest` (trendline breakout and retest)

Idea: a falling line through lower swing highs caps price. When a bar closes
through it with strength, the old resistance should act as support. Rather
than buying the break, wait for price to come back to the line, hold it and
turn up, then enter with the stop just under the retest. This is the common
discretionary "break and retest" pattern; waiting for the retest is meant to
avoid the churn that `swing_trendline` showed on close-through exits.

Status: signal core in `src/session_trader/signals/breakout_retest.py`
(`RetestTracker`, `exit_decision`, `run`), wired as a `Strategy` in
`src/session_trader/backtest/strategy.py` (`BreakoutRetestStrategy`, which
reuses the `swing_trendline` adapter's bar building and incremental pivots).
`BacktestConfig.strategy` takes either strategy's parameters. Tests drive the
adapter and `run` over the same bars and require identical trades, on 1-minute
and on 5-minute bars. Long only.

| Parameter | Default | Range |
|---|---|---|
| `pivot_k` | 3 | 1 to 20 |
| `min_line_bars` | 6 | 1 to 390 |
| `min_touches` | 2 | 2 or 3 |
| `touch_tol_pct` | 0.005 | 0.0 to 0.05 |
| `break_pct` | 0.002 | 0.0 to 0.05 |
| `break_close_pos` | 0.5 | 0.0 to 1.0 |
| `retest_bars` | 10 | 1 to 60 |
| `retest_tol_pct` | 0.003 | 0.0 to 0.05 |
| `fail_tol_pct` | 0.003 | 0.0 to 0.05 |
| `confirm` | `retest_high` | `rejection`, `retest_high`, `breakout_high` |
| `confirm_bars` | 5 | 1 to 30 |
| `stop_buffer_pct` | 0.002 | 0.0 to 0.05 |
| `target_r` | 2.0 | above 0 to 10 |
| `bar_minutes` | 5 | divisors of 390 up to 15 |
| `min_stop_ticks` | 0 (off) | 0 to 100 |
| `stop_atr_mult` | 0.0 (off) | 0.0 to 5.0 |
| `atr_window` | 14 | 2 to 100 |
| `min_break_rvol` | 0.0 (off) | 0.0 to 10.0 |
| `rvol_window` | 12 | 2 to 100 |
| `exit_fill` | `close` | `close`, `limit` |
| `trail_trigger_r` | 0.0 (off) | 0.0 to 10.0 |
| `trail_r` | 1.0 | above 0 to 10.0 |
| `hour_trend` | `any` (off) | `any`, `up`, `down`, `not_up`, `not_down` |
| `week_trend` | `any` (off) | `any`, `up`, `down`, `not_up`, `not_down` |

Defaults are uncalibrated starting points. Bars, pivots and `bar_minutes`
work as in section 7.5.

**Line.** The section 7.5 resistance line (last two confirmed swing highs,
second lower), with the pivots at least `min_line_bars` apart. With
`min_touches = 3`, an earlier confirmed swing high must lie within
`touch_tol_pct` of the line. Each line gets one attempt per session: once it
breaks it is never used again, whether or not a trade follows.

**Break** at bar `t`: `close[t-1] <= line(t-1)` (the first close above, so a
line that becomes known with price already above it is not a break),
`close[t] >= line(t) * (1 + break_pct)`, and the close in the top
`1 - break_close_pos` of the bar's range. With `min_break_rvol > 0`, the
break bar's volume must also be at least `min_break_rvol` times the mean
volume of the `rvol_window` bars before it in the session; a break that
fails only this test leaves the line available. The line is frozen at the
break.

**Retest.** Within `retest_bars` bars after the break, a bar whose low is at
or below `line * (1 + retest_tol_pct)`. The setup fails on any close below
`line * (1 - fail_tol_pct)`, on no retest in time, or on no confirmation
within `confirm_bars` bars of the retest.

**Confirmation** (`confirm`): `rejection`, the retest bar itself closes above
the line in the top half of its range; `retest_high`, a later bar closes
above the retest bar's high; `breakout_high`, a later bar closes above the
break bar's high.

Entry at the confirming close. Stop: the lowest low from the retest bar to the
confirming bar, less `stop_buffer_pct`, moved lower if needed so the
entry-to-stop distance is at least `min_stop_ticks` ticks and `stop_atr_mult`
times the mean true range of the last `atr_window` bars; rounded down to the
tick. The floors exist because on $1 to $5 names a retest stop is often only
3 to 5 cents away, so a one-cent slip through it costs a quarter of R (the
first sweep's stops realized -1.26R). Target:
entry plus `target_r` times the entry-to-stop distance.

Exit, checked in order each bar: `stop`, `target`, `line_fail` (close below
`line * (1 - fail_tol_pct)`), `end_of_data`. How the target is taken depends
on `exit_fill`: with `close`, a close at or above the target is a decision
and the backtester exits on the next bar through the exit ladder at the bid
(so a target often realizes about 1R less than planned on these spreads);
with `limit`, a sell limit at the target rests from the bar after the entry
fills and fills under `backtester.md` section 2's exit rule (at the bid at
the open when it gaps over, else at the target when the bid at the high is a
tick above it). A bar that reaches both the stop and a resting target counts
as a stop. The backtester's 90-minute maximum hold and 15:45 flatten still
apply.

**Trailing stop** (`trail_trigger_r > 0`): R is the entry-to-initial-stop
distance. Once the highest high of the completed bars after the signal bar
reaches `entry + trail_trigger_r * R`, the stop rises to that high less
`trail_r * R`, rounded down to the tick, and never falls (`trail_stop`). In
the backtester the strategy proposes the new stop after each completed bar
(`Strategy.trail_stop`) and the broker raises the resting stop; R in the
reports stays measured from the initial stop, and a stop that fills after
moving is reported as `trail_stop`.

**Trend filters** (`hour_trend`, `week_trend`): at the confirming close, the
hourly and weekly swing structure (paper Definition 3.1 on the last two
confirmed swing highs and lows, `mtf.lines.structure` with the section 7.7
pivot settings) must be in the listed state; `not_up` and `not_down` also
reject `unknown`. Only bars complete at the decision time count (a week is
complete at its last session's close). The structure comes from
`backtest/trend.py` (`TrendOracle`), built from the store's daily
split-adjusted and minute bars; a strategy with a filter on and no oracle
refuses to start. These test the section 7.7 study's exploratory hint
(hourly `up` and weekly `down` at the break were the only cells above zero,
on 15 to 19 trades each).

When wired as a `Strategy`: `limit_price` = `min(ask, close * 1.003)`;
`expected_edge_pct` uses the section 7.4 target form; `confidence` 1.0;
`expected_hold` 30 minutes. The inputs snapshot records both pivots, the
frozen line, the break and retest bars, the retest low and the target.

Sources for the rules (discretionary descriptions, none with numbers):
FX Replay's write-up of Tori Trades' trendline strategy (3+ touches, close
past the line, one attempt per line, 2R or more target), Tradezella's break
and retest playbook (wait for the retest, confirmation candle, stop past the
retest), and an MQL5 article on trendline breakout and retest (line as a
zone, no chase without a retest).

### 7.7 Multi-timeframe trendlines (top-down cascade) and the three questions

Idea, from Tori Trades' practice: draw the trendline on the monthly chart
first, then re-draw it on the weekly, daily and hourly charts, each time
pinning it to that timeframe's swing points. The line that survives is the
one to watch intraday, and a trade needs yes to three questions: has price
broken the line, has it pulled back and retested it, and has the candle
closed? This section turns that process into an algorithm. It is research
code, not yet a `Strategy`: nothing is wired into the backtester or
`strategies.yaml`.

Status: `src/session_trader/signals/mtf/` (`bars.py`, `lines.py`,
`entry.py`, `study.py`, `criteria.py`); study driver
`scripts/research/mtf_study.py`; local chart `scripts/charts/mtf_chart.py`
(`src/session_trader/viz/mtf_chart.py`). Long only.

**Session time.** Every timeframe sits on one axis, `x = session index +
fraction of the 390-minute session elapsed` (`bars.py`). Month, week and day
bars come from split-adjusted daily bars (data-layer.md 1.1); hour and
5-minute bars from minute bars, put on the daily bars' price basis
(`study.align_to_daily`). Each bar records where on the axis its high and
low printed, from the minute data where it exists, so a monthly pivot is
anchored at the day and minute of the extreme ("anchor snapping"). Lines are
straight in log price on this axis, so one line means the same thing on
every timeframe and its slope is a fractional move per session.

**Lines at one timeframe** (`lines.py`). Pivots are `swing.find_pivots`
with order `pivot_k` (section 7.5), only those confirmed before the decision
time and within `lookback_bars`; the last `max_pivots` of each kind are
used. Every pair of same-kind pivots at least `min_span_bars` apart is a
candidate (lows for support, highs for resistance). Tolerance `tol` is
`tol_atr` times the timeframe's mean log true range over `atr_window` bars.
A candidate is scored by *touches* (separate swings within `tol` of the line
without closing through it; consecutive touching bars count once), minus
`violation_penalty` per close through the line between its anchors, plus
`span_weight * log(1 + span)`. More than `max_inside_violations` closes
through between the anchors disqualifies it (the paper's convex-hull rule).
The first close through after the second anchor marks it broken. Live lines
rank above broken ones, then by score.

**The cascade** (`lines.cascade`). Take the best line at the root timeframe.
At each lower timeframe, consider only that timeframe's candidate lines
whose two anchors, and whose value now, lie within `band_atr` times *that
timeframe's* ATR of the parent line. The best of those, or the parent line
itself re-scored at this resolution if it scores at least as well, becomes
the line (`origin` `refined` or `inherited`). The band narrows as the
timeframe shrinks, which is the refinement. A parent that fails the
inside-violation rule at the lower resolution is replaced by a child if one
fits; otherwise it is carried with its violations recorded. Cascades run
from each root (month, week, day, hour) down to the hour.

| Level | `pivot_k` | `lookback_bars` | `min_span_bars` |
|---|---|---|---|
| month | 2 | 72 | 3 |
| week | 3 | 156 | 4 |
| day | 5 | 250 | 10 |
| hour | 5 | 420 | 10 |

All levels: `max_pivots` 12, `tol_atr` 0.25, `band_atr` 1.0, `atr_window`
14. Cascade: `max_inside_violations` 0, `violation_penalty` 3.0,
`span_weight` 0.5. Defaults are uncalibrated starting points.

**In play** (`study.lines_in_play`). At the open and at each hourly close,
the hour-level end of each cascade's resistance line is in play when every
level of its chain is live, it passed the inside-violation rule, it sits
above the last hourly close, and it is within `max_distance_atr` (1.0)
daily ATRs of it. Identical lines from several roots are merged and keep
the highest root.

**The three questions** (`entry.QuestionTracker`, per line, on 5-minute
bars, setups do not carry overnight):

1. *Broken?* A `break_tf` candle (`m5` or `hour`) closes at least
   `break_pct` above the line, its close is in the top `1 - break_close_pos`
   of its range, and the previous close of that timeframe was not already
   past the threshold (it may be the prior session's close, so a gap that
   holds counts). The line is frozen.
2. *Retested?* Within `retest_bars` bars after the break, a bar's low comes
   within `retest_tol_pct` of the line. Any close below
   `line * (1 - fail_tol_pct)` ends the setup.
3. *Candle closed?* `retest_high`: within `confirm_bars` of the retest, a
   candle closes above the retest bar's high. `rejection`: the retest candle
   itself closes above the line in the top half of its range.

Entry at the confirming close, not after `last_entry_minute` (15:00 ET).
Stop: the lowest low since the retest less `stop_buffer_pct`, at least
`min_stop_ticks` ticks away (the floor section 7.6 showed was needed),
rounded down. Target `target_r` R as a resting limit (filled at the target
when the high clears it by a tick). Exits in order: stop (at the worse of
the open and the stop), target, a close below `line * (1 - fail_tol_pct)`,
the 15:55 ET flat. Net R subtracts `cost_pct` of the entry price, the
round-trip cost the reference run measured.

| Parameter | Default | Range |
|---|---|---|
| `break_tf` | `m5` | `m5`, `hour` |
| `break_pct` | 0.002 | 0.0 to 0.05 |
| `break_close_pos` | 0.5 | 0.0 to 1.0 |
| `retest_bars` | 12 | 1 to 78 |
| `retest_tol_pct` | 0.003 | 0.0 to 0.05 |
| `fail_tol_pct` | 0.003 | 0.0 to 0.05 |
| `confirm` | `retest_high` | `retest_high`, `rejection` |
| `confirm_bars` | 6 | 1 to 78 |
| `stop_buffer_pct` | 0.002 | 0.0 to 0.05 |
| `min_stop_ticks` | 10 | 0 to 100 |
| `target_r` | 2.0 | above 0 to 10 |
| `last_entry_minute` | 330 | 0 to 390 |
| `flat_minute` | 385 | 0 to 390 |
| `cost_pct` | 0.0047 | 0.0 to 0.05 |

**Study variants** (`scripts/research/mtf_study.py`): `cascade` (the
method), `unrefined` (each root's line as drawn, never refined: does
refinement help?) and `hour_local` (hourly lines only: does the higher
timeframe add anything?), each with both `break_tf` and both `confirm`
values. One position per symbol at a time; when several lines confirm on
one bar the highest root wins.

**Selection measures** (`criteria.measure`, daily bars, the 250 sessions
before `as_of`): `touch_hold_rate` (share of touches of a live daily line
that closed on the right side), `retest_rate` (share of daily resistance
breaks that came back to the line within 5 sessions without closing back
under it), `break_follow_atr` (median 10-session move after a break, in
daily ATRs), `aligned_levels` (month, week and day in an up structure),
`line_nearby_rate` (sessions with a live day-or-higher resistance line
within one ATR above the close) and `daily_atr_pct`. `touch_hold_null` is
the same hold rate on the name's daily bars shuffled into random order
(`criteria.shuffled_daily`, mean of 3 seeds): the rate a name gets by
chance.

**First results** (phase-0 top 20, 2026-09-02 to 2026-12-05, all defaults,
nothing tuned; written by `mtf_study.py` to `runs/mtf-20260902-20261205/`):

- Every variant is near zero gross and negative after costs. Headline rule
  (`cascade`, `m5` break, `retest_high`): 60 trades, 32% winners, +0.02R
  gross, -0.18R net. Best of the 12: `unrefined`, `m5`, `retest_high`,
  70 trades, +0.09R gross, -0.13R net. Costs are about 0.2R a trade at the
  median 2.3% stop distance.
- The higher timeframes rarely matter intraday: of 776 line-sessions in
  play, 660 were hour-rooted, 80 day, 28 month, 8 week. A monthly or weekly
  line is seldom within a daily ATR of price.
- Refinement did not help: `unrefined` matched or beat `cascade` in every
  pairing, and `hour_local` was as good as either.
- The funnel: about 30% of lines in play break; 71% to 83% of breaks are
  retested within an hour (Bulkowski's throwback rate is 59%); 37% to 50%
  of retests confirm.
- `rejection` confirmation and an hourly break candle were worse than
  `retest_high` on 5-minute candles.
- Selection measures: across 59 names the mean daily `touch_hold_rate`
  (0.52) equals its shuffled null (0.53); 9 names beat their null by 0.10
  or more and 13 fall short by as much, about what chance gives. No measure
  ranked the 20 traded names by result (all Spearman |rho| <= 0.40 on 3 to
  17 trades per name).

**Selection criteria (proposed, not validated).** Hard filters: the
screener's price, liquidity and spread rules (screener.md); at least 250
sessions of daily history; no leveraged or inverse ETFs (eight of the
phase-0 top 60 appear to be). Then rank by `touch_hold_rate - touch_hold_null` (a name
that respects its lines more than chance), `line_nearby_rate` (how often it
offers a setup) and cost per R (`cost_pct * price / stop distance`, lower
is better), and require the hour structure not to be down. None of these
has shown predictive power yet; they are what the next, larger test
should check.

Sources: Tori Trades, "The Trend Is Your Friend Until the End" (log-price
lines through swing pivots, Definition 3.1 and 3.2, the convex-hull remark,
Bulkowski's touch, length and throwback statistics); the three questions
and the month-to-hour process are from her teaching, as relayed by the
operator.

---

## 8. Configuration

`strategies.yaml`:

```yaml
engine:
  index_symbol: IWM
  stale_quote_seconds: 60
  min_expected_edge_pct: 0.0
  max_candidates_per_bar: 3        # equals risk.max_concurrent_positions by default
strategies:
  - name: orb_delayed
    version: 0.1.0
    enabled: true
    params: {range_minutes: 15, min_rel_volume_15m: 2.0, target_r: 1.5}
  - name: vwap_reclaim
    version: 0.1.0
    enabled: true
    params: {}
  - name: relvol_momentum
    version: 0.1.0
    enabled: false
    params: {min_rel_volume: 4.0}
  - name: swing_trendline
    version: 0.1.0
    enabled: false
    params: {pivot_k: 3, min_strength: 0.05}
  - name: breakout_retest
    version: 0.1.0
    enabled: false
    params: {confirm: retest_high, target_r: 2.0}
```

Changes follow `design.md` 6.4: a pull request with a walk-forward report
attached. The loader records the file's hash as part of the session config
hash. Parameters never change mid-session.

---

## 9. Test cases

| Test | Assertion |
|---|---|
| Deterministic replay | Replaying one stored session twice with the same config hash and seed produces byte-identical `candidate` event streams. |
| Look-ahead violation | A test strategy that calls `ctx.bars(symbol, n)` and then asks for a bar at `now()` or later gets `LookAheadError`; a strategy that reads `daily()` on the first bar gets only prior sessions. |
| Forming bar excluded | At 10:03:30 replay time, `bars(symbol, 1)` returns the 10:02 bar, never 10:03. |
| Warm-up honored | `on_bar` is not called before `warmup_bars()` unflagged bars exist; indicators return `None` with partial windows. |
| Flagged bars dropped | Inject an `ohlc_inconsistent` bar; VWAP and relative volume exclude it; snapshot `flagged_dropped` is 1. |
| Snapshot completeness | Every `ctx` call made during `on_bar` appears in `inputs`; a strategy cannot emit a candidate whose inputs are empty. |
| Conflict resolution | Two strategies emit for the same symbol; one survives; the other is journaled with `superseded_by`. |
| Ranking cap | Five candidates with two open positions and max 3: exactly one reaches the risk manager, four are journaled `not_ranked`. |
| Non-positive edge dropped | A candidate whose target minus spread is zero or negative never reaches ranking. |
| Strategy exception isolation | A strategy that raises on bar 7 is disabled, an `incident` is journaled, other strategies keep running. |
| Params validation | Unknown field, out-of-range value, or version mismatch fails load with a clear message. |
| orb_delayed fixture | Synthetic session with a known range and breakout bar emits exactly one candidate with the expected stop and target. |
| vwap_reclaim fixture | Synthetic dip and reclaim emits once; a reclaim on low volume emits nothing. |
| relvol_momentum index filter | Identical stock data with a negative index return emits nothing. |
| Tick rounding | Limits round down, stops round down, to $0.01. |
| swing pivots confirmed late | A swing low at bar `i` is absent from decisions before bar `i + pivot_k` and present from it on. |
| swing_trendline no look-ahead | Running on bars truncated at `t` gives the same lines, strength and events before `t` as the full session. |
| swing_trendline higher lows | A lower second swing low yields no support line; a `structure_break` exit only happens on a bar with no line, and a `close_through` exit only on a close below the line. |
| Strength scale-free | Multiplying all prices by 10 leaves strength unchanged. |
| breakout_retest fixture | A hand-built session breaks a falling line, retests it and confirms: one entry at the expected bar, stop and target, exit at the target; each confirmation variant enters on its own bar. |
| breakout_retest failures | No retest in time, a close back under the line, a wick-only break, a short line, or a missing third touch: no entry. |
| breakout_retest no look-ahead | Running on bars truncated at `t` gives the same break, retest and entry marks before `t`. |
| breakout_retest filters | `min_stop_ticks` and `stop_atr_mult` widen the stop and move the target with it; with `min_break_rvol` a break on flat volume is ignored and a loud one is taken. |
| mtf cascade no look-ahead | The cascade at time `x` on full data equals the cascade on bars truncated to those complete at `x`. |
| mtf refinement | A child line inside the band replaces a parent that fails at the lower resolution; with no child near, the parent is carried (`inherited`). |
| mtf three questions | Break, retest and close give an entry; a wick through is no break; a close back under fails; no retest in time ends the setup. |
| breakout_retest exits (0.3.0) | A resting target exits on the bar that trades through it, where the close rule waits for a close; the trailing stop starts only at `trail_trigger_r` and never falls; a bar that reaches both stop and target is a stop. |
| breakout_retest trend filters | `trend_ok` passes and rejects each structure state as listed; a filter with no oracle refuses to start; `unknown` structure blocks `up`. |
| breakout_retest adapter parity | The backtester adapter and `run` make identical trades on the same 1-minute bars, and identical entries on 5-minute bars. |

## 10. Changelog

- v0.8: `breakout_retest` 0.3.0 adds a resting-limit target (`exit_fill`), a trailing stop (`trail_trigger_r`, `trail_r`) and hourly and weekly trend filters (`hour_trend`, `week_trend`), all off by default.
- v0.7: section 7.7, multi-timeframe trendline cascade (month to hour), the three entry questions on 5-minute bars, selection measures, study and local chart. Research code, not a `Strategy` yet.
- v0.6: `breakout_retest` 0.2.0 adds stop-distance floors (`min_stop_ticks`, `stop_atr_mult`) and a breakout relative-volume filter (`min_break_rvol`), all off by default.
- v0.5: `breakout_retest` 0.1.0 added (section 7.6) with its signal core, adapter and tests.
- v0.4: `swing_trendline` 0.2.0 adds `bar_minutes` (5-minute bars built from 1-minute bars in the backtester).
- v0.3: `swing_trendline` wired as a `Strategy` for the backtester; its confidence mapping added to section 5.
- v0.2: `swing_trendline` added (section 7.5) with its signal core, tests and a local chart.
- v0.1: initial design.
