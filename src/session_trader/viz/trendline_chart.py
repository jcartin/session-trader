"""Self-contained HTML chart of a ``swing_trendline`` run.

One file, inline SVG and a few lines of script for the hover readout; no
network requests, so it opens offline and nothing leaves the machine
(design.md C15: charts are for the operator only).

Panels share the x axis but not a y scale: price on top, trend strength
below. Candles are neutral gray so colour is left for the overlay:
the support line (blue, solid where it was known, dashed where it is drawn
back in hindsight), swing pivots (orange), and entry and exit marks
(triangles with labels, so identity never rests on colour alone).
"""

from __future__ import annotations

import html
import json
import math
from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from session_trader.signals.swing_trendline import SignalRun

ET = ZoneInfo("America/New_York")

W, PAD_L, PAD_R = 1200, 64, 24
PRICE_TOP, PRICE_H = 16, 420
STR_TOP, STR_H = PRICE_TOP + PRICE_H + 36, 120
H = STR_TOP + STR_H + 32

CSS = """
.viz-root{color-scheme:light;--surface-1:#ffffff;--text-primary:#191919;
--text-secondary:#666666;--grid:#e6e6e6;--candle:#8a8a8a;--series-1:#257de0;
--series-2:#f47230;font:13px/1.4 system-ui,-apple-system,sans-serif;
background:var(--surface-1);color:var(--text-primary);padding:16px;max-width:1240px}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{
color-scheme:dark;--surface-1:#191919;--text-primary:#efefef;--text-secondary:#9c9c9c;
--grid:#2e2e2e;--candle:#8c8c8c;--series-1:#338ced;--series-2:#e76624}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;
--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#2e2e2e;--candle:#8c8c8c;
--series-1:#338ced;--series-2:#e76624}
body{margin:0;background:var(--surface-1)}
h1{font-size:18px;margin:0 0 4px}
.sub{color:var(--text-secondary);margin:0 0 12px}
.legend{display:flex;gap:20px;flex-wrap:wrap;margin:0 0 8px;color:var(--text-secondary)}
.legend span{display:inline-flex;align-items:center;gap:6px}
svg text{fill:var(--text-secondary);font-size:11px}
.grid{stroke:var(--grid);stroke-width:1}
.up{fill:var(--surface-1);stroke:var(--candle);stroke-width:1}
.dn{fill:var(--candle);stroke:var(--candle);stroke-width:1}
.wick{stroke:var(--candle);stroke-width:1}
.line{stroke:var(--series-1);stroke-width:2;fill:none}
.line.hind{stroke-dasharray:4 4;opacity:.7}
.piv{fill:var(--series-2);stroke:var(--surface-1);stroke-width:2}
.mark{fill:var(--text-primary);stroke:var(--surface-1);stroke-width:2}
.mark-label{fill:var(--text-primary);font-weight:600}
.trade{stroke:var(--text-secondary);stroke-width:1;stroke-dasharray:2 3}
.str{stroke:var(--series-1);stroke-width:2;fill:none}
.thr{stroke:var(--text-secondary);stroke-width:1;stroke-dasharray:4 3}
.xhair{stroke:var(--text-secondary);stroke-width:1;pointer-events:none}
#tip{position:absolute;pointer-events:none;background:var(--surface-1);
border:1px solid var(--grid);border-radius:6px;padding:6px 8px;font-size:12px;
box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;white-space:nowrap}
table{border-collapse:collapse;margin-top:16px;font-variant-numeric:tabular-nums}
th,td{padding:4px 10px;text-align:right;border-bottom:1px solid var(--grid)}
th{color:var(--text-secondary);font-weight:500}
td:first-child,th:first-child{text-align:left}
.note{color:var(--text-secondary);margin-top:8px}
"""

JS = """
(function(){
const d=JSON.parse(document.getElementById('bars').textContent);
const svg=document.getElementById('chart'),tip=document.getElementById('tip'),
xh=document.getElementById('xhair');
const x0=%(x0)s,step=%(step)s;
svg.addEventListener('mousemove',e=>{
 const r=svg.getBoundingClientRect(),sx=(e.clientX-r.left)*(%(w)s/r.width);
 const i=Math.round((sx-x0)/step);
 if(i<0||i>=d.length){tip.style.display='none';xh.style.display='none';return;}
 const b=d[i],cx=x0+i*step;
 xh.setAttribute('x1',cx);xh.setAttribute('x2',cx);xh.style.display='';
 tip.innerHTML='<b>'+b.t+'</b><br>O '+b.o+'  H '+b.h+'  L '+b.l+'  C '+b.c+
  '<br>Support line: '+(b.lv===null?'none':b.lv.toFixed(3))+
  '<br>Strength: '+(b.s===null?'n/a':b.s.toFixed(3));
 tip.style.display='block';
 const px=e.pageX+14, maxx=window.innerWidth-tip.offsetWidth-8;
 tip.style.left=Math.min(px,maxx)+'px';tip.style.top=(e.pageY+14)+'px';});
svg.addEventListener('mouseleave',()=>{tip.style.display='none';xh.style.display='none';});
})();
"""


def _fmt_time(ts: datetime | None, i: int) -> str:
    if ts is None:
        return f"bar {i}"
    if ts.tzinfo is None:
        return ts.strftime("%H:%M")
    return ts.astimezone(ET).strftime("%H:%M ET")


def _nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    span = hi - lo
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=raw)
    start = (lo // step + 1) * step
    out, v = [], start
    while v < hi:
        out.append(round(v, 6))
        v += step
    return out


def render_html(
    run: SignalRun,
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    times: Sequence[datetime] | None = None,
    title: str = "swing_trendline",
    subtitle: str = "",
) -> str:
    n = run.n_bars
    lo = min(lows)
    hi = max(highs)
    pad = (hi - lo) * 0.06 or 0.05
    lo, hi = lo - pad, hi + pad
    plot_w = W - PAD_L - PAD_R
    step = plot_w / max(n - 1, 1)
    bw = max(1.0, min(6.0, step * 0.6))

    def x(i: float) -> float:
        return PAD_L + i * step

    def y(p: float) -> float:
        return PRICE_TOP + (hi - p) / (hi - lo) * PRICE_H

    tlabel = [_fmt_time(times[i] if times else None, i) for i in range(n)]
    parts: list[str] = []

    # grid and price axis
    for v in _nice_ticks(lo, hi):
        parts.append(
            f'<line class="grid" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y(v):.1f}" '
            f'y2="{y(v):.1f}"/><text x="{PAD_L - 8}" y="{y(v) + 4:.1f}" '
            f'text-anchor="end">{v:.2f}</text>'
        )
    xt_every = max(1, n // 8)
    for i in range(0, n, xt_every):
        parts.append(
            f'<text x="{x(i):.1f}" y="{STR_TOP + STR_H + 20}" '
            f'text-anchor="middle">{html.escape(tlabel[i])}</text>'
        )

    # candles
    for i in range(n):
        o, h, lw, c = opens[i], highs[i], lows[i], closes[i]
        cls = "up" if c >= o else "dn"
        top, bot = y(max(o, c)), y(min(o, c))
        parts.append(
            f'<line class="wick" x1="{x(i):.1f}" x2="{x(i):.1f}" '
            f'y1="{y(h):.1f}" y2="{y(lw):.1f}"/>'
            f'<rect class="{cls}" x="{x(i) - bw / 2:.1f}" y="{top:.1f}" '
            f'width="{bw:.1f}" height="{max(bot - top, 1):.1f}"/>'
        )

    # support lines: solid while in force, dashed back to the first pivot
    # A line stops being drawn at the first close below it (broken), even if
    # it is still the latest pair of higher lows.
    spans: dict[tuple[int, int], list[int]] = {}
    broken: set[tuple[int, int]] = set()
    for t, line in enumerate(run.lines):
        if line is None:
            continue
        key = (line.p1.index, line.p2.index)
        if key in broken:
            continue
        spans.setdefault(key, [t, t])[1] = t
        if closes[t] < line.value_at(t):
            broken.add(key)
    for t, line in enumerate(run.lines):
        if line is None:
            continue
        key = (line.p1.index, line.p2.index)
        if key not in spans:
            continue
        a, b = spans.pop(key)
        parts.append(
            f'<line class="line hind" x1="{x(line.p1.index):.1f}" '
            f'y1="{y(line.p1.price):.1f}" x2="{x(a):.1f}" y2="{y(line.value_at(a)):.1f}"/>'
            f'<line class="line" x1="{x(a):.1f}" y1="{y(line.value_at(a)):.1f}" '
            f'x2="{x(b):.1f}" y2="{y(line.value_at(b)):.1f}"/>'
        )

    # pivots
    for p in run.pivots:
        if p.confirmed_at >= n:
            continue
        off = 7 if p.kind == "low" else -7
        parts.append(
            f'<circle class="piv" cx="{x(p.index):.1f}" cy="{y(p.price) + off:.1f}" r="4">'
            f"<title>swing {p.kind} {p.price:.2f} at {html.escape(tlabel[p.index])}, "
            f"confirmed {html.escape(tlabel[p.confirmed_at])}</title></circle>"
        )

    # trades
    for k, tr in enumerate(run.trades, 1):
        e, xx = tr.entry, tr.exit
        parts.append(
            f'<line class="trade" x1="{x(e.index):.1f}" y1="{y(e.price):.1f}" '
            f'x2="{x(xx.index):.1f}" y2="{y(xx.price):.1f}"/>'
        )
        ex, ey = x(e.index), y(lows[e.index]) + 14
        parts.append(
            f'<path class="mark" d="M{ex:.1f},{ey - 7:.1f} l6,10 h-12z">'
            f"<title>entry {k}: {e.price:.2f}, stop {e.stop:.2f}</title></path>"
            f'<text class="mark-label" x="{ex:.1f}" y="{ey + 16:.1f}" '
            f'text-anchor="middle">B{k}</text>'
        )
        sx, sy = x(xx.index), y(highs[xx.index]) - 14
        parts.append(
            f'<path class="mark" d="M{sx:.1f},{sy + 7:.1f} l6,-10 h-12z">'
            f"<title>exit {k}: {xx.price:.2f} ({xx.reason})</title></path>"
            f'<text class="mark-label" x="{sx:.1f}" y="{sy - 8:.1f}" '
            f'text-anchor="middle">S{k}</text>'
        )

    # strength panel (its own y scale; a separate chart, not a second axis)
    svals = [s for s in run.strength if s is not None]
    thr = run.params.min_strength
    slo = min([0.0, thr, *svals]) if svals else -0.1
    shi = max([thr, *svals]) if svals else 0.1
    spad = (shi - slo) * 0.1 or 0.05
    slo, shi = slo - spad, shi + spad

    def ys(v: float) -> float:
        return STR_TOP + (shi - v) / (shi - slo) * STR_H

    parts.append(
        f'<text x="{PAD_L}" y="{STR_TOP - 8}" style="font-weight:600">'
        f"Trend strength (slope ÷ return volatility)</text>"
    )
    for v in (slo + spad, 0.0, shi - spad):
        parts.append(
            f'<line class="grid" x1="{PAD_L}" x2="{W - PAD_R}" y1="{ys(v):.1f}" '
            f'y2="{ys(v):.1f}"/><text x="{PAD_L - 8}" y="{ys(v) + 4:.1f}" '
            f'text-anchor="end">{v:.2f}</text>'
        )
    parts.append(
        f'<line class="thr" x1="{PAD_L}" x2="{W - PAD_R}" y1="{ys(thr):.1f}" '
        f'y2="{ys(thr):.1f}"/><text x="{W - PAD_R}" y="{ys(thr) - 4:.1f}" '
        f'text-anchor="end">entry threshold {thr:g}</text>'
    )
    seg: list[str] = []
    for i, s in enumerate(run.strength):
        if s is None:
            if len(seg) > 1:
                parts.append(f'<polyline class="str" points="{" ".join(seg)}"/>')
            seg = []
            continue
        seg.append(f"{x(i):.1f},{ys(s):.1f}")
    if len(seg) > 1:
        parts.append(f'<polyline class="str" points="{" ".join(seg)}"/>')

    parts.append(
        f'<line id="xhair" class="xhair" x1="0" x2="0" y1="{PRICE_TOP}" '
        f'y2="{STR_TOP + STR_H}" style="display:none"/>'
    )

    bars_json = json.dumps(
        [
            {
                "t": tlabel[i],
                "o": opens[i],
                "h": highs[i],
                "l": lows[i],
                "c": closes[i],
                "lv": (round(run.lines[i].value_at(i), 4) if run.lines[i] else None),
                "s": (round(run.strength[i], 4) if run.strength[i] is not None else None),
            }
            for i in range(n)
        ]
    ).replace("</", "<\\/")

    rows = []
    for k, tr in enumerate(run.trades, 1):
        r = tr.r_multiple
        rows.append(
            f"<tr><td>{k}</td><td>{html.escape(tlabel[tr.entry.index])}</td>"
            f"<td>{tr.entry.price:.2f}</td><td>{tr.entry.stop:.2f}</td>"
            f"<td>{tr.entry.strength:.3f}</td><td>{html.escape(tlabel[tr.exit.index])}</td>"
            f"<td>{tr.exit.price:.2f}</td><td>{tr.exit.reason.replace('_', ' ')}</td>"
            f"<td>{tr.gross_return * 100:+.2f}%</td>"
            f"<td>{'' if r is None else f'{r:+.2f}'}</td></tr>"
        )
    table = (
        "<table><thead><tr><th>#</th><th>Entry</th><th>Price</th><th>Stop</th>"
        "<th>Strength</th><th>Exit</th><th>Price</th><th>Reason</th>"
        "<th>Gross</th><th>R</th></tr></thead><tbody>"
        + ("".join(rows) or '<tr><td colspan="10">No signals in this window.</td></tr>')
        + "</tbody></table>"
    )

    p = run.params
    params_txt = (
        f"pivot_k={p.pivot_k}, vol_window={p.vol_window}, "
        f"min_strength={p.min_strength:g}, "
        f"max_entry_distance_pct={p.max_entry_distance_pct:g}, "
        f"stop_buffer_pct={p.stop_buffer_pct:g}"
    )
    swatch = '<svg width="{w}" height="12">{s}</svg>'
    legend = (
        '<div class="legend">'
        f"<span>{swatch.format(w=24, s=line_sw)}Support line (as known)</span>"
        f"<span>{swatch.format(w=24, s=hind_sw)}Drawn back to first pivot</span>"
        f"<span>{swatch.format(w=12, s=piv_sw)}Swing pivot</span>"
        f"<span>{swatch.format(w=12, s=b_sw)}B entry</span>"
        f"<span>{swatch.format(w=12, s=s_sw)}S exit</span>"
        "</div>"
    )
    js = JS % {"x0": PAD_L, "step": step, "w": W}
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f'<body><div class="viz-root"><h1>{html.escape(title)}</h1>'
        f'<p class="sub">{html.escape(subtitle)}</p>{legend}'
        f'<svg id="chart" viewBox="0 0 {W} {H}" width="100%" role="img" '
        f'aria-label="{html.escape(title)} price chart with trendline signals">'
        + "".join(parts)
        + "</svg>"
        + table
        + '<p class="note">Signal marks only: prices are bar closes (or the stop), '
        "with no spread, slippage, fees or sizing. Not a backtest. "
        f"Parameters: {html.escape(params_txt)}.</p>"
        f'<div id="tip"></div><script type="application/json" id="bars">{bars_json}</script>'
        f"<script>{js}</script></div></body></html>"
    )


line_sw = '<line x1="0" x2="24" y1="6" y2="6" class="line"/>'
hind_sw = '<line x1="0" x2="24" y1="6" y2="6" class="line hind"/>'
piv_sw = '<circle cx="6" cy="6" r="4" class="piv"/>'
b_sw = '<path class="mark" d="M6,1 l5,9 h-10z"/>'
s_sw = '<path class="mark" d="M6,11 l5,-9 h-10z"/>'
