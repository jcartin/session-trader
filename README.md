# Session Trader

A personal, single-account system for bounded-window intraday trading of
listed US stocks priced between $1 and $5. It produces ranked trade
recommendations, optionally executes them, and is flat when deactivated.

Project name is a working title.

Scope, deliberately: one person, one account in that person's own name, their
own money only. No other people's money, no publishing or selling of
signals, no pooled vehicle. Each of those would change the legal status of
the activity (see `docs/regulatory-and-constraints.md` section 2) and is a
decision to take with counsel, not a feature to add.

- `docs/README.md`: index of the design document set (eleven documents covering every component, operations and the agent's role)
- `CLAUDE.md`: rules for an AI agent working in this repository

## Running phase 0

Create a `.env` file in the repository root (it is gitignored) with your
Alpaca **paper** keys. Never put live keys here.

```
ALPACA_API_KEY=your-paper-key-id
ALPACA_SECRET_KEY=your-paper-secret
ALPACA_PAPER=true
ALPACA_FEED=sip
```

`sip` (all exchanges) works on the free plan for data older than 15 minutes,
which is all these scripts request; `iex` is one exchange and understates
volume and spreads in thin names (design.md C6).

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e .
python scripts/phase0/measure_universe.py --out data/phase0 --delisted SYM1,SYM2
```

Then fetch minute bars for the top names and chart one:

```bash
python scripts/ingest/fetch_minute_bars.py --universe data/phase0/q2_universe.csv --top 20 --days 30
python scripts/charts/trendline_chart.py --store data --symbol ABCD --out out/abcd.html
```

Both scripts only read market data; neither can place an order.

## Trendline signal and chart

```bash
pip install -e '.[dev]'
python scripts/charts/trendline_chart.py --demo --out out/trendline.html
pytest && ruff check src tests scripts/charts
```

See `docs/signal-engine.md` section 7.5. Charts are local files for your own
use only.

## Backtest

```bash
python scripts/backtest/run_backtest.py --store data --start 2026-10-01 --end 2026-11-30 \
    --universe data/phase0/q2_universe.csv --top 20 \
    --spreads data/phase0/q3_microstructure.csv --out runs
```

Replays stored minute bars through `swing_trendline` (or `breakout_retest`,
through the sweep below), the risk chain and the
realistic fill model, and writes `runs/<run id>/` with the config, data
manifest, trades, fills and `report.md`. Fetch bars first (above); the window
needs about 20 earlier sessions in the store for the ADV input. See
`docs/backtester.md` section 12 for what this first slice models and what it
does not yet.

To tune on one window and judge on a later one:

```bash
python scripts/backtest/sweep.py --store data --tune 2026-09-02:2026-10-30 \
    --test 2026-11-02:2026-12-05 --universe data/phase0/q2_universe.csv --top 20 \
    --spreads data/phase0/q3_microstructure.csv --out runs
```

Add `--strategy breakout_retest` to sweep the trendline breakout-and-retest
strategy (`docs/signal-engine.md` section 7.6) instead of `swing_trendline`.

Status: design phase plus the phase 0 measurement script, the swing
trendline signal core, the Alpaca minute-bar store and backtester slice A. See `docs/design.md` section 10 for the roadmap.
