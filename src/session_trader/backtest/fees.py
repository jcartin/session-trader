"""Date-ranged regulatory fee table (docs/backtester.md section 6).

Each entry has ``from``, an optional inclusive ``to``, and any of the rate
fields. For a given day and field, the entry with the latest ``from`` that
covers the day and defines the field wins, so a dated waiver overrides the
annual rate it sits inside. ``DEFAULT_FEES`` mirrors the table in
backtester.md section 6 plus the historical rates a 2024 to 2026 backtest
needs; ``FeeSchedule.from_yaml`` loads the same shape from a file.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any

import yaml

RATE_FIELDS = (
    "sec_section31_per_million_sold",
    "finra_taf_per_share_sold",
    "finra_taf_cap_per_trade",
    "cat_fee_per_share",
)

DEFAULT_FEES: list[dict[str, Any]] = [
    # SEC Section 31. Fiscal 2024 rate from 2024-05-22; $0 from 2025-05-14
    # (SEC fee rate advisory 2025-2); $20.60 from 2026-04-04 (design.md C8).
    {"from": date(2024, 5, 22), "sec_section31_per_million_sold": 27.80},
    {"from": date(2025, 5, 14), "sec_section31_per_million_sold": 0.0},
    {"from": date(2026, 4, 4), "sec_section31_per_million_sold": 20.60},
    # FINRA TAF: $0.000166 capped at $8.30 in 2024 and 2025, $0.000195 capped
    # at $9.79 from 2026 (SR-FINRA-2024-019), waived Q4 2026 (design.md C8).
    {"from": date(2024, 1, 1), "finra_taf_per_share_sold": 0.000166,
     "finra_taf_cap_per_trade": 8.30},
    {"from": date(2026, 1, 1), "finra_taf_per_share_sold": 0.000195,
     "finra_taf_cap_per_trade": 9.79},
    {"from": date(2026, 10, 1), "to": date(2026, 12, 31), "finra_taf_per_share_sold": 0.0},
    # CAT: placeholder until confirmed from the broker schedule.
    {"from": date(2024, 1, 1), "cat_fee_per_share": 0.000035},
]
DEFAULT_COMMISSION_PER_SHARE = 0.0


class FeeSchedule:
    def __init__(self, entries: list[dict[str, Any]], commission_per_share: float = 0.0):
        for e in entries:
            unknown = set(e) - {"from", "to", *RATE_FIELDS}
            if unknown:
                raise ValueError(f"unknown fee fields: {sorted(unknown)}")
            if "from" not in e:
                raise ValueError("every fee entry needs 'from'")
        self.entries = sorted(entries, key=lambda e: e["from"])
        self.commission_per_share = commission_per_share

    @classmethod
    def default(cls) -> FeeSchedule:
        return cls(DEFAULT_FEES, DEFAULT_COMMISSION_PER_SHARE)

    @classmethod
    def from_yaml(cls, path: Path) -> FeeSchedule:
        raw = yaml.safe_load(Path(path).read_text())
        commission = 0.0
        entries = []
        for item in raw:
            if set(item) == {"commission_per_share"}:
                commission = float(item["commission_per_share"])
            else:
                entries.append(item)
        return cls(entries, commission)

    def rate(self, name: str, day: date) -> float:
        best = None
        for e in self.entries:
            if name in e and e["from"] <= day and (e.get("to") is None or day <= e["to"]):
                best = e
        if best is None:
            raise LookupError(f"no {name} rate covers {day}")
        return float(best[name])

    def fees(self, side: str, qty: int, price: float, day: date) -> float:
        """Total fees in dollars for one fill, unrounded."""
        total = self.commission_per_share * qty + self.rate("cat_fee_per_share", day) * qty
        if side == "sell":
            total += self.rate("sec_section31_per_million_sold", day) * qty * price / 1e6
            taf = self.rate("finra_taf_per_share_sold", day) * qty
            total += min(taf, self.rate("finra_taf_cap_per_trade", day))
        if not math.isfinite(total):
            raise ValueError("non-finite fee")
        return total
