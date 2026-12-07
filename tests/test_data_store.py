from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from session_trader.marketdata.alpaca import bars_to_frame, session_window
from session_trader.marketdata.store import (
    MINUTE_SCHEMA,
    read_minute_bars,
    session_dates,
    write_minute_bars,
)

# 2026-11-30 is a Monday; 09:30 ET = 14:30 UTC in November (EST).
OPEN_UTC = datetime(2026, 11, 30, 14, 30, tzinfo=UTC)


def bars(symbol, start, n, price=2.0, vendor="alpaca"):
    return pl.DataFrame(
        {
            "symbol": [symbol] * n,
            "ts": [start + timedelta(minutes=i) for i in range(n)],
            "open": [price] * n,
            "high": [price + 0.01] * n,
            "low": [price - 0.01] * n,
            "close": [price] * n,
            "volume": [100] * n,
            "vendor": [vendor] * n,
        }
    )


def test_write_then_read_roundtrip(tmp_path):
    write_minute_bars(bars("ABCD", OPEN_UTC, 30), tmp_path)
    df = read_minute_bars(tmp_path, "ABCD")
    assert len(df) == 30
    assert df.schema == pl.Schema(MINUTE_SCHEMA)
    assert (tmp_path / "raw/alpaca/bars_1m/ABCD/2026-11.parquet").exists()


def test_rewrite_is_idempotent_and_last_write_wins(tmp_path):
    write_minute_bars(bars("ABCD", OPEN_UTC, 30), tmp_path)
    write_minute_bars(bars("ABCD", OPEN_UTC + timedelta(minutes=20), 20, price=2.5), tmp_path)
    df = read_minute_bars(tmp_path, "ABCD")
    assert len(df) == 40
    assert df["ts"].is_sorted()
    assert df.filter(pl.col("ts") == OPEN_UTC + timedelta(minutes=25))["close"][0] == 2.5


def test_month_partitions_split_by_utc_month(tmp_path):
    dec = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    write_minute_bars(pl.concat([bars("ABCD", OPEN_UTC, 5), bars("ABCD", dec, 5)]), tmp_path)
    files = sorted(p.name for p in (tmp_path / "raw/alpaca/bars_1m/ABCD").glob("*.parquet"))
    assert files == ["2026-11.parquet", "2026-12.parquet"]
    assert session_dates(read_minute_bars(tmp_path, "ABCD")) == [
        date(2026, 11, 30),
        date(2026, 12, 1),
    ]


def test_regular_session_filter_and_date_range(tmp_path):
    premarket = OPEN_UTC - timedelta(minutes=60)
    write_minute_bars(bars("ABCD", premarket, 60 + 390 + 30), tmp_path)  # 08:30 to 16:30 ET
    df = read_minute_bars(tmp_path, "ABCD")
    assert len(df) == 390
    assert len(read_minute_bars(tmp_path, "ABCD", regular_session_only=False)) == 480
    assert read_minute_bars(tmp_path, "ABCD", date(2026, 12, 1), date(2026, 12, 2)).is_empty()


def test_naive_timestamps_are_treated_as_utc(tmp_path):
    df = bars("ABCD", OPEN_UTC, 3).with_columns(pl.col("ts").dt.replace_time_zone(None))
    write_minute_bars(df, tmp_path)
    assert read_minute_bars(tmp_path, "ABCD")["ts"][0] == OPEN_UTC


def test_bad_symbol_rejected(tmp_path):
    with pytest.raises(ValueError):
        write_minute_bars(bars("../x", OPEN_UTC, 1), tmp_path)


def test_missing_symbol_reads_empty(tmp_path):
    assert read_minute_bars(tmp_path, "NONE").is_empty()


def test_bars_to_frame_from_sdk_objects():
    b = SimpleNamespace(
        timestamp=OPEN_UTC,
        open=2,
        high=2.1,
        low=1.9,
        close=2.05,
        volume=1200.0,
        trade_count=None,
        vwap=2.01,
    )
    df = bars_to_frame({"ABCD": [b]})
    assert df.schema == pl.Schema(MINUTE_SCHEMA)
    assert df.row(0, named=True)["vendor"] == "alpaca"
    assert df["trade_count"][0] is None
    assert bars_to_frame({}).is_empty()


def test_session_window_clips_recent_data():
    now = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    t0, t1 = session_window(date(2026, 11, 30), date(2026, 12, 1), now=now)
    assert t0 == datetime(2026, 11, 30, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert t1 == now - timedelta(minutes=20)
    with pytest.raises(ValueError):
        session_window(date(2026, 12, 2), date(2026, 12, 1))
