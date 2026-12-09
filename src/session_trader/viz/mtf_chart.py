"""Local HTML explorer for the multi-timeframe trendline cascade.

One self-contained file (inline data, CSS and script, no network requests),
so it opens offline and nothing leaves the machine (design.md C15: charts
are for the operator only).

For each symbol and each *snapshot* (a decision time: every trade the study
took, plus the latest session) it shows the process top-down:

1. Month, 2. Week, 3. Day, 4. Hour panels, each on its own window and a log
   price scale. In every panel, the cascade's line at that level is solid and
   labelled with its root and origin (local, refined, inherited); the parent
   line it was refined from is dashed, with the search band shaded for the
   focused root. The window of the next panel down is shaded as a lens.
5. The 5-minute session with the three questions marked: 1 break, 2 retest,
   3 candle close (entry), then the stop, target and exit.

Colour encodes the root timeframe of a line (month, week, day, hour). Every
line also carries a text label, so identity never rests on colour alone.
"""

from __future__ import annotations

import html
import json
import math
from dataclasses import dataclass

from session_trader.signals.mtf.bars import TFBars
from session_trader.signals.mtf.lines import HTF_LEVELS, CascadeParams, LineFit, cascade
from session_trader.signals.mtf.study import SymbolData, Trade

WINDOW = {"month": 72, "week": 104, "day": 160, "hour": 140}


def _r(v: float, n: int = 4) -> float:
    return round(v, n)


def _bars(tf: TFBars, lo: int, hi: int) -> list[list[float]]:
    return [
        [
            _r(tf.x_start[i]), _r(tf.x_end[i]), tf.open[i], tf.high[i], tf.low[i], tf.close[i],
        ]
        for i in range(lo, hi)
    ]


def _fit(f: LineFit) -> dict:
    L = f.line
    return {
        "level": f.level,
        "origin": f.origin,
        "x1": _r(L.x1),
        "y1": _r(L.y1, 6),
        "x2": _r(L.x2),
        "y2": _r(L.y2, 6),
        "touches": f.touches,
        "viol": f.inside_violations,
        "broken": None if f.broken_at is None else _r(f.broken_at),
        "band": _r(f.band, 5),
        "tol": _r(f.tol, 5),
    }


@dataclass(frozen=True, slots=True)
class Snapshot:
    label: str
    x: float  # decision time (session time)
    trade: Trade | None = None


def snapshot_payload(sd: SymbolData, snap: Snapshot, params: CascadeParams) -> dict:
    x = snap.x
    levels = {}
    for lv in HTF_LEVELS:
        st = sd.states.get(lv)
        if st is None:
            continue
        n = st.tf.completed(x)
        lo = max(0, n - WINDOW[lv])
        piv = [
            [_r(st.anchor(p)[0]), p.price, 1 if p.kind == "high" else 0]
            for p in st.pivots
            if p.confirmed_at < n and p.index >= lo
        ]
        levels[lv] = {"lo": lo, "hi": n, "pivots": piv}
    chains = []
    for kind in ("resistance", "support"):
        for root in HTF_LEVELS:
            if root not in sd.states:
                continue
            f = cascade(sd.states, x, root, kind, params)
            if f is None:
                continue
            chains.append({"root": root, "kind": kind, "fits": [_fit(c) for c in f.chain()]})
    out: dict = {"label": snap.label, "x": _r(x), "levels": levels, "chains": chains}
    t = snap.trade
    if t is not None:
        m5 = sd.frames["m5"]
        r = t.result
        day0 = math.floor(m5.x_start[r.entry.index] + 1e-9)
        lo = m5.completed(day0)
        hi = m5.completed(day0 + 1.0)
        out["m5"] = {
            "bars": _bars(m5, lo, hi),
            "break": _r(m5.x_end[r.entry.break_index]),
            "retest": _r(m5.x_end[r.entry.retest_index]),
            "retest_low": r.entry.retest_low,
            "entry": _r(m5.x_end[r.entry.index]),
            "price": r.entry.price,
            "stop": r.entry.stop,
            "target": r.entry.target,
            "exit": _r(m5.x_end[r.exit_index]),
            "exit_price": r.exit_price,
            "reason": r.reason,
            "r_gross": _r(r.r_gross, 2),
            "r_net": _r(r.r_net, 2),
            "root": t.root,
            "roots": t.roots,
            "origins": t.origins,
            "line": _fit(t.fit) if t.fit is not None else None,
        }
    return out


def symbol_payload(
    sd: SymbolData, snaps: list[Snapshot], params: CascadeParams, days: list[str]
) -> dict:
    frames = {}
    for lv in HTF_LEVELS:
        tf = sd.frames.get(lv)
        if tf is not None:
            frames[lv] = _bars(tf, 0, len(tf))
    return {
        "symbol": sd.symbol,
        "days": days,
        "frames": frames,
        "snapshots": [snapshot_payload(sd, s, params) for s in snaps],
    }


CSS = """
.viz-root{color-scheme:light;--surface-1:#ffffff;--text-primary:#191919;
--text-secondary:#666666;--grid:#e6e6e6;--candle:#8a8a8a;--lens:rgba(37,125,224,.07);
--s-month:#257de0;--s-week:#f47230;--s-day:#00b894;--s-hour:#6a4ce2;--pos:#008a17;--neg:#ec4647;
font:13px/1.45 system-ui,-apple-system,sans-serif;background:var(--surface-1);
color:var(--text-primary);padding:16px 20px;max-width:1280px}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{
color-scheme:dark;--surface-1:#191919;--text-primary:#efefef;--text-secondary:#9c9c9c;
--grid:#2e2e2e;--candle:#8c8c8c;--lens:rgba(51,140,237,.12);--s-month:#338ced;
--s-week:#e76624;--s-day:#00a888;--s-hour:#9887ef;--pos:#0aac23;--neg:#eb6263}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;
--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#2e2e2e;--candle:#8c8c8c;
--lens:rgba(51,140,237,.12);--s-month:#338ced;--s-week:#e76624;--s-day:#00a888;
--s-hour:#9887ef;--pos:#0aac23;--neg:#eb6263}
body{margin:0;background:var(--surface-1)}
h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 6px}
h3{font-size:14px;margin:14px 0 2px}
.sub,.note{color:var(--text-secondary)}.sub{margin:0 0 12px}
.controls{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin:10px 0;
position:sticky;top:0;background:var(--surface-1);padding:8px 0;z-index:2;
border-bottom:1px solid var(--grid)}
select,button{font:inherit;padding:3px 8px;border-radius:6px;border:1px solid var(--grid);
background:var(--surface-1);color:var(--text-primary)}
button[aria-pressed=true]{border-color:var(--text-secondary);font-weight:600}
.legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--text-secondary)}
.legend button{display:inline-flex;gap:6px;align-items:center}
.sw{width:18px;height:3px;border-radius:2px;display:inline-block}
.panel{margin:6px 0 2px}.ptitle{display:flex;gap:10px;align-items:baseline}
.ptitle b{font-size:14px}.ptitle span{color:var(--text-secondary)}
svg text{fill:var(--text-secondary);font-size:11px}
svg .lbl{font-weight:600;fill:var(--text-primary)}
.grid{stroke:var(--grid);stroke-width:1}.wick{stroke:var(--candle)}
.up{fill:var(--surface-1);stroke:var(--candle)}.dn{fill:var(--candle);stroke:var(--candle)}
.lens{fill:var(--lens)}.now{stroke:var(--text-secondary);stroke-dasharray:2 3}
.piv{stroke:var(--surface-1);stroke-width:1.5}
.q{font-weight:700;fill:var(--text-primary);font-size:12px}
.qdot{fill:var(--text-primary);stroke:var(--surface-1);stroke-width:2}
.lvl{stroke-width:1;stroke-dasharray:5 3}
#tip{position:absolute;pointer-events:none;background:var(--surface-1);
border:1px solid var(--grid);border-radius:6px;padding:6px 8px;font-size:12px;
box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;white-space:nowrap;z-index:5}
table{border-collapse:collapse;margin:8px 0;font-variant-numeric:tabular-nums}
th,td{padding:3px 10px;text-align:right;border-bottom:1px solid var(--grid)}
th{color:var(--text-secondary);font-weight:500}
td:first-child,th:first-child{text-align:left}
.steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px;margin:8px 0}
.step{border:1px solid var(--grid);border-radius:8px;padding:8px 10px}
.step b{display:block;margin-bottom:2px}
.qbox{display:flex;gap:18px;flex-wrap:wrap;margin:4px 0 8px}
.qbox div{border:1px solid var(--grid);border-radius:8px;padding:6px 10px}
"""

JS = r"""
const DATA=JSON.parse(document.getElementById('data').textContent);
const LV=['month','week','day','hour'],NAME={month:'Month',week:'Week',day:'Day',hour:'Hour'};
const W=1240,PL=58,PR=150,H=230,PT=12,PB=22;
const st={sym:0,snap:0,kind:'resistance',roots:new Set(LV),focus:null};
const $=s=>document.querySelector(s);
const tip=$('#tip');
function el(tag,attrs,parent){const e=document.createElementNS('http://www.w3.org/2000/svg',tag);
 for(const k in attrs)e.setAttribute(k,attrs[k]);if(parent)parent.appendChild(e);return e;}
function color(r){return `var(--s-${r})`;}
function dayLabel(days,x){const i=Math.min(Math.max(Math.floor(x+1e-9),0),days.length-1);return days[i];}
function ticks(lo,hi){const out=[];const span=Math.log10(hi/lo);let steps=[1,2,5];
 let p=Math.pow(10,Math.floor(Math.log10(lo)));
 for(let k=0;k<60;k++){for(const s of steps){const v=s*p;if(v>=lo&&v<=hi)out.push(v);}p*=10;if(p>hi)break;}
 if(out.length<3){out.length=0;for(let i=0;i<=4;i++)out.push(lo*Math.pow(hi/lo,i/4));}
 return out.length>7?out.filter((_,i)=>i%2==0):out;}
function fmt(v){return v>=10?v.toFixed(1):v.toFixed(2);}

// map session time to pixels through bar positions (no gaps on the session axis)
function xmap(bars){const n=bars.length,x0=bars[0][0],x1=bars[n-1][1];
 const pw=W-PL-PR;return x=>PL+(x-x0)/(x1-x0)*pw;}

function drawPanel(host,lv,bars,opts){
 const svg=el('svg',{viewBox:`0 0 ${W} ${H}`,width:'100%',role:'img',
  'aria-label':`${NAME[lv]||lv} bars with trendlines`},host);
 if(!bars.length){el('text',{x:PL,y:40},svg).textContent='No bars at this level yet';return;}
 const X=xmap(bars);
 let lo=Infinity,hi=-Infinity;for(const b of bars){lo=Math.min(lo,b[4]);hi=Math.max(hi,b[3]);}
 for(const v of opts.extra||[]){lo=Math.min(lo,v);hi=Math.max(hi,v);}
 const pad=Math.log(hi/lo)*0.08||0.02;const ylo=Math.log(lo)-pad,yhi=Math.log(hi)+pad;
 const Y=v=>PT+(yhi-Math.log(v))/(yhi-ylo)*(H-PT-PB);const Yl=y=>PT+(yhi-y)/(yhi-ylo)*(H-PT-PB);
 for(const v of ticks(Math.exp(ylo),Math.exp(yhi))){el('line',{class:'grid',x1:PL,x2:W-PR,y1:Y(v),y2:Y(v)},svg);
  el('text',{x:PL-6,y:Y(v)+4,'text-anchor':'end'},svg).textContent=fmt(v);}
 if(opts.lens){el('rect',{class:'lens',x:X(Math.max(opts.lens[0],bars[0][0])),y:PT,
  width:Math.max(2,X(opts.lens[1])-X(Math.max(opts.lens[0],bars[0][0]))),height:H-PT-PB},svg);}
 const step=(W-PL-PR)/bars.length,bw=Math.max(1,Math.min(7,step*0.62));
 const nt=6;for(let k=0;k<nt;k++){const b=bars[Math.floor(k*(bars.length-1)/(nt-1))];
  el('text',{x:X((b[0]+b[1])/2),y:H-6,'text-anchor':'middle'},svg).textContent=opts.tlabel(b);}
 for(const b of bars){const cx=X((b[0]+b[1])/2),up=b[5]>=b[2];
  el('line',{class:'wick',x1:cx,x2:cx,y1:Y(b[3]),y2:Y(b[4])},svg);
  const t=Y(Math.max(b[2],b[5])),bo=Y(Math.min(b[2],b[5]));
  el('rect',{class:up?'up':'dn',x:cx-bw/2,y:t,width:bw,height:Math.max(1,bo-t)},svg);}
 const xa=bars[0][0],xb=bars[bars.length-1][1];
 const clipId='c'+Math.random().toString(36).slice(2);
 const cp=el('clipPath',{id:clipId},svg);el('rect',{x:PL,y:PT,width:W-PL-PR,height:H-PT-PB},cp);
 const g=el('g',{'clip-path':`url(#${clipId})`},svg);
 const labels=[];
 for(const L of opts.lines||[]){
  const yAt=x=>L.y2+(L.y2-L.y1)/(L.x2-L.x1)*(x-L.x2);
  const from=Math.max(xa,Math.min(L.x1,xb)),to=Math.min(xb,L.broken||xb);
  if(L.band&&L.showBand){const pts=[];const N=40;
   for(let i=0;i<=N;i++){const x=from+(xb-from)*i/N;pts.push(`${X(x)},${Yl(yAt(x)+L.band)}`);}
   for(let i=N;i>=0;i--){const x=from+(xb-from)*i/N;pts.push(`${X(x)},${Yl(yAt(x)-L.band)}`);}
   el('polygon',{points:pts.join(' '),fill:color(L.root),opacity:0.12},g);}
  const attrs={x1:X(from),y1:Yl(yAt(from)),x2:X(to),y2:Yl(yAt(to)),stroke:color(L.root),
   'stroke-width':L.dashed?1.5:2.4,fill:'none'};
  if(L.dashed)attrs['stroke-dasharray']='6 4';
  const ln=el('line',attrs,g);
  if(L.broken&&L.broken<xb){el('line',{x1:X(to),y1:Yl(yAt(to)),x2:X(xb),y2:Yl(yAt(xb)),
   stroke:color(L.root),'stroke-width':1,'stroke-dasharray':'1 4',fill:'none'},g);}
  if(!L.dashed){for(const [ax,ay] of [[L.x1,L.y1],[L.x2,L.y2]]){if(ax>=xa&&ax<=xb)
   el('circle',{cx:X(ax),cy:Yl(ay),r:5,fill:'var(--surface-1)',stroke:color(L.root),'stroke-width':2},g);}
   labels.push({y:Yl(yAt(xb)),L});}
  ln.addEventListener('mousemove',e=>showTip(e,L.tip));ln.addEventListener('mouseleave',hideTip);
  ln.style.cursor='help';ln.setAttribute('pointer-events','stroke');ln.setAttribute('stroke-linecap','round');
 }
 labels.sort((a,b)=>a.y-b.y);let last=-99;
 for(const o of labels){let y=Math.max(PT+8,Math.min(H-PB-2,o.y));if(y-last<13)y=last+13;last=y;
  el('rect',{x:W-PR+6,y:y-5,width:12,height:3,rx:1.5,fill:color(o.L.root)},svg);
  const off=o.y<PT?' ↑':o.y>H-PB?' ↓':'';
  el('text',{x:W-PR+22,y:y+4,class:'lbl'},svg).textContent=o.L.label+off;}
 for(const p of opts.pivots||[]){if(p[0]<xa||p[0]>xb)continue;
  el('circle',{class:'piv',cx:X(p[0]),cy:Y(p[1]),r:3.2,fill:p[2]?'var(--neg)':'var(--pos)'},svg);}
 if(opts.marks)opts.marks(svg,X,Y);
 // hover readout
 const ov=el('rect',{x:PL,y:PT,width:W-PL-PR,height:H-PT-PB,fill:'transparent'},svg);
 ov.addEventListener('mousemove',e=>{const r=svg.getBoundingClientRect();
  const sx=(e.clientX-r.left)*(W/r.width);const i=Math.max(0,Math.min(bars.length-1,Math.floor((sx-PL)/step)));
  const b=bars[i];showTip(e,`<b>${opts.tlabel(b,true)}</b><br>O ${fmt(b[2])} H ${fmt(b[3])} L ${fmt(b[4])} C ${fmt(b[5])}`);});
 ov.addEventListener('mouseleave',hideTip);
 svg.insertBefore(ov,svg.querySelector('g'));
 return svg;}
function showTip(e,h){tip.innerHTML=h;tip.style.display='block';
 const mx=window.innerWidth-tip.offsetWidth-8;tip.style.left=Math.min(e.pageX+14,mx)+'px';tip.style.top=(e.pageY+14)+'px';}
function hideTip(){tip.style.display='none';}

const ORIGIN={local:'drawn here',refined:'refined here',inherited:'carried down'};
function render(){
 const S=DATA.symbols[st.sym],snap=S.snapshots[st.snap],days=S.days;
 const host=$('#panels');host.innerHTML='';
 const ranges={};
 for(const lv of LV){const L=snap.levels[lv];if(!L)continue;
  const bars=S.frames[lv].slice(L.lo,L.hi);ranges[lv]=bars.length?[bars[0][0],bars[bars.length-1][1]]:null;}
 LV.forEach((lv,i)=>{
  const L=snap.levels[lv];if(!L)return;
  const bars=S.frames[lv].slice(L.lo,L.hi);
  const lines=[];
  for(const ch of snap.chains){if(ch.kind!==st.kind&&st.kind!=='both')continue;if(!st.roots.has(ch.root))continue;
   const k=ch.fits.findIndex(f=>f.level===lv);if(k<0)continue;const f=ch.fits[k];
   const focus=st.focus===null||st.focus===ch.root;
   if(k>0&&focus){const p=ch.fits[k-1];
    lines.push({...p,root:ch.root,dashed:true,band:f.band,showBand:true,
     tip:`Parent line from ${NAME[p.level]} (root ${NAME[ch.root]}), band ±${(100*f.band).toFixed(1)}%`});}
   const tag=ch.kind==='resistance'?'R':'S';
   lines.push({...f,root:ch.root,dashed:false,kind:ch.kind,
    label:`${NAME[ch.root][0]}·${tag} ${f.origin} · ${f.touches}t`,
    tip:`<b>${NAME[ch.root]}-rooted ${ch.kind}</b>, ${ORIGIN[f.origin]} on ${NAME[lv]} bars<br>`+
     `anchors ${dayLabel(days,f.x1)} → ${dayLabel(days,f.x2)}<br>${f.touches} touches, `+
     `${f.viol} closes through between anchors<br>slope ${(100*(f.y2-f.y1)/(f.x2-f.x1)).toFixed(2)}% per session<br>`+
     (f.broken?`broken ${dayLabel(days,f.broken)}`:'live')});}
  const seen={};const merged=[];
  for(const l of lines){if(l.dashed){merged.push(l);continue;}const k=l.x1+'|'+l.x2+'|'+l.kind;
   if(seen[k]){seen[k].label=NAME[l.root][0]+','+seen[k].label;continue;}seen[k]=l;merged.push(l);}
  lines.length=0;lines.push(...merged);
  const wrap=document.createElement('div');wrap.className='panel';
  const nxt=LV[i+1];
  const desc={month:'Find the best line through monthly swing pivots.',
   week:'Re-draw it with weekly pivots inside the band around the monthly line.',
   day:'Again with daily pivots; the band narrows to one daily ATR.',
   hour:'The hourly line is the one the three questions are asked against.'}[lv];
  wrap.innerHTML=`<div class="ptitle"><b>${i+1} · ${NAME[lv]}</b><span>${desc} ${bars.length} bars to ${dayLabel(days,snap.x-1e-6)}.</span></div>`;
  host.appendChild(wrap);
  drawPanel(wrap,lv,bars,{lines,pivots:L.pivots,lens:nxt&&ranges[nxt]?ranges[nxt]:null,
   tlabel:(b,full)=>{const d=dayLabel(days,b[0]);if(lv==='hour'){const m=Math.round((b[0]%1)*390)+570;
    return full?`${d} ${String(Math.floor(m/60)).padStart(2,'0')}:${String(m%60).padStart(2,'0')} ET`:d.slice(5);}
    return lv==='month'?d.slice(0,7):(full?d:d.slice(2));}});
 });
 // 5-minute panel
 const q=$('#qpanel');q.innerHTML='';
 if(!snap.m5){q.innerHTML='<p class="note">Pick a trade snapshot to see the three questions on 5-minute bars.</p>';return;}
 const M=snap.m5;const fin=M.line;
 const tm=x=>{const m=Math.round(((x-1e-9)%1)*390)+570;return `${String(Math.floor(m/60)).padStart(2,'0')}:${String(m%60).padStart(2,'0')}`;};
 q.innerHTML=`<div class="qbox"><div><b>1 · Broken?</b> close above the line at ${tm(M.break)}</div>
  <div><b>2 · Retested?</b> low ${fmt(M.retest_low)} back at the line by ${tm(M.retest)}</div>
  <div><b>3 · Candle closed?</b> close ${fmt(M.price)} above the retest high at ${tm(M.entry)}</div>
  <div><b>Result</b> ${M.reason.replace('_',' ')} at ${tm(M.exit)}, ${M.r_gross>=0?'+':''}${M.r_gross}R gross, ${M.r_net>=0?'+':''}${M.r_net}R after costs</div></div>
  <p class="note">Line: ${NAME[M.root]}-rooted resistance (path ${M.origins}${M.roots.includes('+')?'; also found from '+M.roots:''}). Stop ${fmt(M.stop)}, target ${fmt(M.target)}.</p>`;
 const lines=fin?[{...fin,root:M.root,dashed:false,label:`${NAME[M.root][0]}·R line`,tip:'The hour-level line in play'}]:[];
 drawPanel(q,'m5',M.bars,{lines,extra:[M.stop,M.target],tlabel:(b)=>tm(b[0]+2e-9),marks:(svg,X,Y)=>{
  const lvl=(p,c,t)=>{el('line',{class:'lvl',x1:X(M.entry),x2:X(M.exit),y1:Y(p),y2:Y(p),stroke:c},svg);
   el('text',{x:X(M.exit)+4,y:Y(p)+4},svg).textContent=t;};
  lvl(M.stop,'var(--neg)','stop');lvl(M.target,'var(--pos)','target');
  const at=x=>{const b=M.bars.find(b=>Math.abs(b[1]-x)<1e-3);return b;};
  [[M.break,'1',b=>b[5]],[M.retest,'2',b=>b[4]],[M.entry,'3',b=>b[5]]].forEach(([x,t,f])=>{const b=at(x);if(!b)return;
   const cx=X((b[0]+b[1])/2),cy=Y(f(b));el('circle',{class:'qdot',cx,cy,r:4},svg);
   el('text',{class:'q',x:cx,y:t==='2'?cy+16:cy-9,'text-anchor':'middle'},svg).textContent=t;});
  const b=at(M.exit);if(b){const cx=X((b[0]+b[1])/2);
   el('path',{d:`M${cx-5},${Y(M.exit_price)-6}L${cx+5},${Y(M.exit_price)-6}L${cx},${Y(M.exit_price)}Z`,fill:'var(--text-primary)'},svg);
   el('text',{class:'q',x:cx,y:Y(M.exit_price)-10,'text-anchor':'middle'},svg).textContent='exit';}
 }});
}
function setup(){
 const ss=$('#sym');DATA.symbols.forEach((s,i)=>{const o=document.createElement('option');o.value=i;
  o.textContent=`${s.symbol} (${s.snapshots.length-1} trades)`;ss.appendChild(o);});
 const sn=$('#snap');
 function fillSnaps(){sn.innerHTML='';DATA.symbols[st.sym].snapshots.forEach((s,i)=>{
  const o=document.createElement('option');o.value=i;o.textContent=s.label;sn.appendChild(o);});st.snap=0;sn.value=0;}
 ss.onchange=()=>{st.sym=+ss.value;fillSnaps();render();};
 sn.onchange=()=>{st.snap=+sn.value;render();};
 document.querySelectorAll('[data-kind]').forEach(b=>b.onclick=()=>{st.kind=b.dataset.kind;
  document.querySelectorAll('[data-kind]').forEach(x=>x.setAttribute('aria-pressed',x===b));render();});
 document.querySelectorAll('[data-root]').forEach(b=>b.onclick=()=>{const r=b.dataset.root;
  st.focus=st.focus===r?null:r;document.querySelectorAll('[data-root]').forEach(x=>x.setAttribute('aria-pressed',x.dataset.root===st.focus));render();});
 fillSnaps();render();}
setup();
"""


def render_html(payload: dict, title: str, subtitle: str, summary_html: str = "") -> str:
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    legend = "".join(
        f'<button data-root="{r}" aria-pressed="false"><span class="sw" '
        f'style="background:var(--s-{r})"></span>{r.title()}-rooted</button>'
        for r in HTF_LEVELS
    )
    steps = "".join(
        f'<div class="step"><b>{h}</b>{t}</div>'
        for h, t in (
            ("1 · Pivots", ("Swing highs and lows of order k at each timeframe, each "
             "anchored at the session and minute its extreme printed.")),
            ("2 · Best line", ("Every pair of recent same-kind pivots is a candidate in "
             "log price. Score: separate touches, minus closes through between the "
             "anchors, plus a little for span. Live lines first.")),
            ("3 · Refine", ("One level down, keep only lines through that level's pivots "
             "that stay inside a band of one ATR (of the lower level) around the parent "
             "at both anchors and now. Best one wins; none fits, the parent is carried.")),
            ("4 · In play", ("A refined hourly resistance line that is live at every level, "
             "above the last close and within one daily ATR of it.")),
            ("5 · Three questions", ("On 5-minute candles: 1 a close through the line, "
             "2 a pullback to it, 3 a candle that closes above the pullback high.")),
        )
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{CSS}</style></head><body><div class="viz-root">
<h1>{html.escape(title)}</h1><p class="sub">{html.escape(subtitle)}</p>
<div class="steps">{steps}</div>
<div class="controls">
<label>Symbol <select id="sym"></select></label>
<label>Snapshot <select id="snap"></select></label>
<span><button data-kind="resistance" aria-pressed="true">Resistance</button>
<button data-kind="support" aria-pressed="false">Support</button>
<button data-kind="both" aria-pressed="false">Both</button></span>
<span class="legend">{legend}</span>
</div>
<p class="note">Solid: the line at that level, labelled root·kind, origin and touches
(hover for details). Dashed with shading: the parent line and the band searched for the
focused root (click a root to focus). Dotted: the line after it broke. Shaded column: the
window of the next panel down. Green and red dots: confirmed swing lows and highs.</p>
<div id="panels"></div>
<h2>5 · The three questions, on 5-minute bars</h2>
<div id="qpanel"></div>
{summary_html}
<div id="tip"></div>
<script type="application/json" id="data">{data}</script>
<script>{JS}</script>
</div></body></html>
"""


__all__ = ["CascadeParams", "Snapshot", "render_html", "snapshot_payload", "symbol_payload"]
