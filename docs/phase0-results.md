# Phase 0 Results

Status: v1.0, 2026-12-07. Measured with `scripts/phase0/measure_universe.py`
(data-layer.md section 8) on the Alpaca SIP feed, 60-session lookback, run
2026-12-07 on the operator's machine. Raw CSVs stay in the gitignored
`data/phase0/`; this document records the numbers that replace the design's
assumptions.

---

## 1. Summary

| Question | Answer | Design impact |
|---|---|---|
| Q1 account fields | Pattern-day-trader fields still present | Risk manager keeps reading `daytrade_count` and `daytrading_buying_power` |
| Q2 universe size | 487 listed symbols, $1 to $5, ADV at least $2M | Universe is large enough; no need to loosen the ADV floor |
| Q3 spreads (top 50) | Median 0.27 %, median p90 0.35 % | Top names are far tighter than the C3 prior; the prior stays as a fallback only |
| Q3 bar sparsity | Median 387 of 390 minute bars per session | Replayer must tolerate missing bars, never fabricate them |
| Q3 LULD | 24 of 50 names had a simulated breach in 60 sessions | Halt simulation is required, not optional |
| Q4 delisted | Daily bars served through the last listed session | A survivorship-free universe can be built from Alpaca alone |

---

## 2. Q1: account fields

The account payload still carries the day-trade era fields after June 2026:
`daytrade_count`, `daytrading_buying_power`, `pattern_day_trader`.

Buying power fields present: `buying_power`, `daytrading_buying_power`,
`effective_buying_power`, `intraday_adjustments`,
`non_marginable_buying_power`, `options_buying_power`, `regt_buying_power`.

## 3. Q2: universe

487 tradable listed symbols closed between $1 and $5 with at least $2M average
daily dollar volume.

| Percentile | ADV ($M) |
|---|---|
| p10 | 2.4 |
| p25 | 3.3 |
| p50 | 6.5 |
| p75 | 15.6 |
| p90 | 44.5 |

181 of the 487 trade at least $10M a day. The distribution is heavily skewed:
the top 50 (used for Q3) all trade more than $44M a day.

## 4. Q3: microstructure of the top 50 by ADV

Spreads are percent of mid, sampled from SIP NBBO quotes at four times of day
across the lookback (median 78 samples per symbol).

| Measure | Median across names | Range |
|---|---|---|
| Median spread | 0.27 % | 0.12 % to 2.32 % |
| p90 spread | 0.35 % | 0.18 % to 4.67 % |
| Minute bars per session | 387 | 161 to 389 |
| Simulated LULD breaches (60 sessions) | 0 | 0 to 68 |

- 10 of 50 names have a median spread above 0.5 %; spread is a per-symbol
  property, so the screener's 1.5 % spread gate (design.md section 5) still
  does real work.
- 10 of 50 names average fewer than 380 bars a session.
- LULD breaches are concentrated: 223 in total, 24 names with at least one,
  10 names with 5 or more.
- These are the most liquid names in the band. The tail of the 487 will be
  wider and sparser, so the backtester must not apply top-50 numbers to it.

Historical NBBO quotes are available from Alpaca on the SIP feed, so the
backtester's spread source 1 and 2 (backtester.md section 4) are feasible
without a second vendor.

## 5. Q4: delisted coverage

| Symbol | Daily bars | First | Last |
|---|---|---|---|
| EXPR | 90 | 2023-12-11 | 2024-04-19 |
| BIG | 186 | 2023-12-11 | 2024-09-06 |
| TUP | 193 | 2023-12-11 | 2024-09-17 |
| SAVE | 236 | 2023-12-11 | 2024-11-15 |
| NKLA | 302 | 2023-12-11 | 2025-02-25 |
| TUPBQ, SAVEQ, NKLAQ | 0 | | |

Alpaca keeps listed history for names delisted in 2024 and 2025 up to their
last listed session. The post-delisting OTC tickers return nothing, which is
fine because OTC is out of scope (design.md C12). Alpaca passes the
data-layer.md section 8 vendor test; no Polygon fallback is needed for
survivorship.

## 6. Changes to design assumptions

- **Spread prior** (backtester.md section 4): keep 1.0 to 1.5 % as the
  no-history fallback, but expect almost every fill in the top of the
  universe to be priced from stored NBBO or a per-symbol model. Reports
  should flag runs where the prior prices more than 10 % of fills.
- **Halts**: simulated LULD halts run by default in every backtest.
- **Universe**: built point-in-time from active plus inactive assets, never
  from today's list.

## 7. Changelog

- v1.0: first run results, SIP feed, 2026-12-07.
