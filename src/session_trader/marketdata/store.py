"""Raw minute-bar storage in the layout of docs/data-layer.md section 1.

    <root>/raw/<vendor>/bars_1m/<SYMBOL>/<YYYY-MM>.parquet

Partitions are by UTC month of the bar open time. Bars are stored as
received (unadjusted). Writes merge with what is already on disk, keyed on
(symbol, ts), so re-running a fetch is idempotent and a partial month never
wipes the rest of that month.
"""

from __future__ import annotations

from datetime import date, time
from pathlib import Path

import polars as pl

MINUTE_SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.String(),
    "ts": pl.Datetime("us", "UTC"),
    "open": pl.Float64(),
    "high": pl.Float64(),
    "low": pl.Float64(),
    "close": pl.Float64(),
    "volume": pl.Int64(),
    "trade_count": pl.Int64(),
    "vwap": pl.Float64(),
    "vendor": pl.String(),
}


def conform(df: pl.DataFrame) -> pl.DataFrame:
    """Cast to MINUTE_SCHEMA, adding missing optional columns as nulls."""
    missing = [
        c
        for c in ("symbol", "ts", "open", "high", "low", "close", "volume", "vendor")
        if c not in df.columns
    ]
    if missing:
        raise ValueError(f"missing columns: {missing}")
    for c in ("trade_count", "vwap"):
        if c not in df.columns:
            df = df.with_columns(pl.lit(None).alias(c))
    dtype = df.schema["ts"]
    if not isinstance(dtype, pl.Datetime):
        raise TypeError(f"ts must be a datetime column, got {dtype}")
    ts = pl.col("ts")
    ts = (
        ts.dt.replace_time_zone("UTC")
        if dtype.time_zone is None
        else ts.dt.convert_time_zone("UTC")
    )
    df = df.with_columns(ts.cast(pl.Datetime("us", "UTC")).alias("ts"))
    return df.select([pl.col(c).cast(t) for c, t in MINUTE_SCHEMA.items()])


def _symbol_dir(root: Path, vendor: str, symbol: str) -> Path:
    if not symbol or "/" in symbol or symbol.startswith("."):
        raise ValueError(f"bad symbol {symbol!r}")
    return Path(root) / "raw" / vendor / "bars_1m" / symbol.upper()


def write_minute_bars(df: pl.DataFrame, root: Path) -> list[Path]:
    """Merge bars into their monthly partitions. Returns the files written."""
    if df.is_empty():
        return []
    df = conform(df).with_columns(pl.col("ts").dt.strftime("%Y-%m").alias("_month"))
    written = []
    for (vendor, symbol, month), part in df.group_by(["vendor", "symbol", "_month"]):
        path = _symbol_dir(root, vendor, symbol) / f"{month}.parquet"
        part = part.drop("_month")
        if path.exists():
            part = pl.concat([pl.read_parquet(path), part])
        part = part.unique(subset=["symbol", "ts"], keep="last").sort("ts")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        part.write_parquet(tmp)
        tmp.replace(path)
        written.append(path)
    return sorted(written)


def read_minute_bars(
    root: Path,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
    vendor: str = "alpaca",
    regular_session_only: bool = True,
) -> pl.DataFrame:
    """Bars for one symbol between ET dates ``start`` and ``end`` inclusive.

    With ``regular_session_only``, keeps bars whose open time is 09:30 to
    15:59 ET (docs/signal-engine.md section 6).
    """
    d = _symbol_dir(root, vendor, symbol)
    files = sorted(d.glob("*.parquet"))
    if not files:
        return pl.DataFrame(schema=MINUTE_SCHEMA)
    df = pl.concat([pl.read_parquet(f) for f in files]).sort("ts")
    et = pl.col("ts").dt.convert_time_zone("America/New_York")
    if start is not None:
        df = df.filter(et.dt.date() >= start)
    if end is not None:
        df = df.filter(et.dt.date() <= end)
    if regular_session_only:
        df = df.filter((et.dt.time() >= time(9, 30)) & (et.dt.time() < time(16, 0)))
    return df


def session_dates(df: pl.DataFrame) -> list[date]:
    """Distinct ET trading dates present in a bar frame."""
    if df.is_empty():
        return []
    s = df.select(pl.col("ts").dt.convert_time_zone("America/New_York").dt.date().unique())
    return sorted(s.to_series().to_list())


# Daily bars: one file per symbol, split-adjusted (docs/data-layer.md section 1.1).
DAILY_ADJUSTMENT = "split"


def _daily_path(root: Path, vendor: str, symbol: str) -> Path:
    d = _symbol_dir(root, vendor, symbol).parent.parent / f"bars_1d_{DAILY_ADJUSTMENT}"
    return d / f"{symbol.upper()}.parquet"


def write_daily_bars(df: pl.DataFrame, root: Path) -> list[Path]:
    """Merge daily bars into ``raw/<vendor>/bars_1d_split/<SYMBOL>.parquet``.

    A re-fetch replaces overlapping rows: split adjustment is applied as of
    the fetch, so after a new split every earlier row changes and the newest
    fetch must win.
    """
    if df.is_empty():
        return []
    df = conform(df)
    written = []
    for (vendor, symbol), part in df.group_by(["vendor", "symbol"]):
        path = _daily_path(root, vendor, symbol)
        if path.exists():
            old = pl.read_parquet(path)
            old = old.filter(~pl.col("ts").is_in(part["ts"].implode()))
            if not old.is_empty() and not part.is_empty():
                # a fresh fetch that starts later than the file would mix
                # adjustment bases; keep only old rows before the new range
                old = old.filter(pl.col("ts") < part["ts"].min())
            part = pl.concat([old, part])
        part = part.unique(subset=["symbol", "ts"], keep="last").sort("ts")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        part.write_parquet(tmp)
        tmp.replace(path)
        written.append(path)
    return sorted(written)


def read_daily_bars(
    root: Path,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
    vendor: str = "alpaca",
) -> pl.DataFrame:
    """Split-adjusted daily bars for ET dates ``start`` to ``end`` inclusive."""
    path = _daily_path(root, vendor, symbol)
    if not path.exists():
        return pl.DataFrame(schema=MINUTE_SCHEMA)
    df = pl.read_parquet(path).sort("ts")
    d = pl.col("ts").dt.convert_time_zone("America/New_York").dt.date()
    if start is not None:
        df = df.filter(d >= start)
    if end is not None:
        df = df.filter(d <= end)
    return df
