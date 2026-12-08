"""Write the local multi-timeframe trendline explorer (one offline HTML file).

Usage:
    python scripts/charts/mtf_chart.py --start 2026-09-02 --end 2026-12-05
    python scripts/charts/mtf_chart.py --symbols NIO,RIG --start 2026-09-02 --end 2026-12-05 \
        --study runs/mtf-20260902-20261205

Snapshots per symbol: the latest session, then every trade of the headline
configuration (cascade lines, 5-minute break, retest-high confirmation). With
--study, the study's summary.html fragment is appended. Output stays on this
machine (design.md C15).
"""

from __future__ import annotations

import argparse
import math
from datetime import date
from pathlib import Path

from session_trader.signals.mtf.bars import SESSION_MINUTES
from session_trader.signals.mtf.entry import EntryParams
from session_trader.signals.mtf.lines import CascadeParams
from session_trader.signals.mtf.study import load_symbol, run_symbol
from session_trader.viz.mtf_chart import Snapshot, render_html, symbol_payload


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--start", type=date.fromisoformat, required=True)
    ap.add_argument("--end", type=date.fromisoformat, required=True)
    ap.add_argument("--symbols", help="comma-separated; default: every symbol with minute bars")
    ap.add_argument("--root", type=Path, default=Path("data"))
    ap.add_argument("--study", type=Path, help="study output dir with summary.html")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    if a.symbols:
        syms = [s.strip().upper() for s in a.symbols.split(",")]
    else:
        syms = sorted(
            p.name for p in (a.root / "raw/alpaca/bars_1m").iterdir() if not p.name.startswith(".")
        )
    cp, ep = CascadeParams(), EntryParams()
    out_syms = []
    for sym in syms:
        sd = load_symbol(a.root, sym, cp)
        if sd is None or "m5" not in sd.frames:
            continue
        trades, _ = run_symbol(sd, a.start, a.end, "cascade", cp, ep)
        last = max(d for d in sd.cal.days if d <= a.end)
        snaps = [Snapshot(f"{last} close (latest)", sd.cal.x(last) + 1.0)]
        m5 = sd.frames["m5"]
        for t in trades:
            xb = m5.x_start[t.result.entry.break_index]
            day = math.floor(xb + 1e-9)
            hour = math.floor((xb - day) * SESSION_MINUTES / 60) * 60 / SESSION_MINUTES
            label = f"{t.day} trade: {t.root}-rooted, {t.result.reason}, {t.result.r_net:+.2f}R"
            snaps.append(Snapshot(label, day + hour, t))
        days = [d.isoformat() for d in sd.cal.days]
        out_syms.append(symbol_payload(sd, snaps, cp, days))
        print(f"  {sym}: {len(trades)} trades")
    summary = ""
    if a.study and (a.study / "summary.html").exists():
        summary = (a.study / "summary.html").read_text()
    out = a.out or (a.study or Path("runs")) / "mtf-trendlines.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    html = render_html(
        {"symbols": out_syms},
        "Top-down trendlines: month → week → day → hour → the three questions",
        f"Phase-0 names, {a.start} to {a.end}. Lines and entries use only bars complete "
        "at each decision time. Research view; local only.",
        summary,
    )
    out.write_text(html)
    print(f"wrote {out} ({len(html) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
