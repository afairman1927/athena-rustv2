#!/usr/bin/env python3
"""
ATHENA - Trade Variable Lab
===========================
Reads vix_trades.json and builds a self-contained interactive HTML dashboard
that slices CLOSED trades by every meaningful variable, showing win rate,
profit factor, and expectancy side by side for each bucket.

Design notes
------------
* Only CLOSED trades are used for outcome stats. A trade counts as closed when
  it carries a numeric `premium_pnl` (i.e. an exit was recorded). Entries with
  no exit are reported in the data-health banner but excluded from win/PF math.
* No third-party deps. Pure stdlib. The output HTML embeds its data and has no
  external CDN calls, so it opens offline by double-click.
* Small samples are flagged, not hidden. Buckets with n < MIN_N are marked so
  you never mistake noise for signal. This matters a lot early on.

Usage
-----
    python trade_analyzer.py                      # defaults: ../vix_trades.json -> ../reports/trade_variable_dashboard.html
    python trade_analyzer.py path/to/trades.json  # custom input
    python trade_analyzer.py trades.json --out out.html
"""

import sys, os, json, argparse, math, datetime as dt
from collections import defaultdict, Counter

MIN_N = 5  # buckets below this are flagged as "thin" (directional only)


# --------------------------------------------------------------------------- #
# Loading / classification
# --------------------------------------------------------------------------- #
def load_trades(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):  # tolerate {"trades": [...]}
        data = data.get("trades", [])
    return data


def is_closed(t):
    return isinstance(t.get("premium_pnl"), (int, float))


def parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s)
    except Exception:
        return None


def dte(t):
    """Days from entry to expiry (option days-to-expiry at entry)."""
    exp = t.get("expiry")
    ent = parse_ts(t.get("entry_timestamp"))
    if not exp or not ent:
        return None
    try:
        ed = dt.datetime.strptime(str(exp), "%Y%m%d").date()
    except Exception:
        return None
    return (ed - ent.date()).days


def reason_category(t):
    r = (t.get("reason") or "").lower()
    if "reversion" in r:
        return "confirmed reversion"
    if "give-back" in r or "give back" in r:
        return "peak give-back"
    if "upper band" in r:
        return "band cross (upper)"
    if "lower band" in r:
        return "band cross (lower)"
    if "stop" in r or "loss" in r:
        return "stop / loss"
    return "other"


# --------------------------------------------------------------------------- #
# Bucketers : each returns a label string (or None to drop the trade)
# --------------------------------------------------------------------------- #
def bkt_range(value, edges, fmt="{:g}"):
    """edges = ascending list. Returns 'a-b' style label."""
    if value is None:
        return None
    lo = None
    for e in edges:
        if value < e:
            if lo is None:
                return "< " + fmt.format(e)
            return fmt.format(lo) + "-" + fmt.format(e)
        lo = e
    return "≥ " + fmt.format(edges[-1])


VARIABLES = [
    # (key, nice label, fn(trade)->bucket label, sort hint)
    ("side", "Option side", lambda t: t.get("side"), None),
    ("zabs", "Entry |z-score|",
     lambda t: bkt_range(abs(t["entry_zscore"]) if isinstance(t.get("entry_zscore"), (int, float)) else None,
                         [2.5, 3.0, 3.5, 4.0], "{:.1f}"), "num"),
    ("vix", "Entry VIX level",
     lambda t: bkt_range(t.get("entry_vix"), [18, 19, 20, 21, 22], "{:.0f}"), "num"),
    ("prem", "Entry premium ($)",
     lambda t: bkt_range(t.get("entry_premium"), [0.6, 0.9, 1.2], "{:.2f}"), "num"),
    ("hold", "Hold time (min)",
     lambda t: bkt_range(t.get("held_min"), [1, 2, 4], "{:g}"), "num"),
    ("hour", "Entry hour (ET)",
     lambda t: (lambda d: f"{d.hour:02d}:00" if d else None)(parse_ts(t.get("entry_timestamp"))), "num"),
    ("dow", "Day of week",
     lambda t: (lambda d: d.strftime("%a") if d else None)(parse_ts(t.get("entry_timestamp"))), None),
    ("dte", "Days to expiry",
     lambda t: (lambda x: None if x is None else (f"{x} DTE" if x <= 7 else "8+ DTE"))(dte(t)), "num"),
    ("exit", "Exit reason", reason_category, None),
]

# Variables explicitly checked for having no variance, so we can say so.
CONSTANT_CANDIDATES = [("session", "Session"), ("entry_regime", "Entry regime")]


# --------------------------------------------------------------------------- #
# Stats
# --------------------------------------------------------------------------- #
def bucket_stats(trades):
    n = len(trades)
    pnls = [t["premium_pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    gp = sum(p for p in pnls if p > 0)
    gl = abs(sum(p for p in pnls if p < 0))
    total = sum(pnls)
    win_rate = 100.0 * len(wins) / n if n else 0.0
    expectancy = total / n if n else 0.0
    if gl == 0:
        pf = math.inf if gp > 0 else None
    else:
        pf = gp / gl
    return {
        "n": n, "wins": len(wins), "win_rate": win_rate,
        "pf": (None if pf is None else (9999.0 if pf == math.inf else round(pf, 3))),
        "pf_inf": pf == math.inf,
        "expectancy": round(expectancy, 4),
        "total": round(total, 4),
    }


def sort_key(label, hint):
    if label is None:
        return (9, "")
    if hint == "num":
        # pull first number out of the label for ordering
        digits = ""
        started = False
        for ch in label:
            if ch.isdigit() or ch == "." or (ch == "-" and not started):
                digits += ch
                started = True
            elif started and ch != "-":
                break
        try:
            return (0, float(digits))
        except Exception:
            return (1, label)
    dow_order = {d: i for i, d in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])}
    if label in dow_order:
        return (0, dow_order[label])
    return (1, label)


def build_variable(closed, key, label, fn, hint):
    groups = defaultdict(list)
    for t in closed:
        try:
            b = fn(t)
        except Exception:
            b = None
        if b is None:
            continue
        groups[b].append(t)
    buckets = []
    for b, ts in groups.items():
        s = bucket_stats(ts)
        s["bucket"] = b
        s["thin"] = s["n"] < MIN_N
        buckets.append(s)
    buckets.sort(key=lambda s: sort_key(s["bucket"], hint))
    # discrimination spreads over buckets with n>=3
    usable = [b for b in buckets if b["n"] >= 3]
    wr = [b["win_rate"] for b in usable]
    ex = [b["expectancy"] for b in usable]
    spread_wr = (max(wr) - min(wr)) if len(wr) >= 2 else 0.0
    spread_ex = (max(ex) - min(ex)) if len(ex) >= 2 else 0.0
    best = max(buckets, key=lambda b: (b["win_rate"], b["n"])) if buckets else None
    return {
        "key": key, "label": label, "buckets": buckets,
        "n_buckets": len(buckets), "usable_buckets": len(usable),
        "spread_wr": round(spread_wr, 1), "spread_ex": round(spread_ex, 4),
        "best_bucket": (best["bucket"] if best else None),
        "best_wr": (round(best["win_rate"], 1) if best else None),
        "best_n": (best["n"] if best else None),
    }


def analyze(trades):
    closed = [t for t in trades if is_closed(t)]
    overall = bucket_stats(closed) if closed else None
    holds = [t["held_min"] for t in closed if isinstance(t.get("held_min"), (int, float))]
    constants = []
    for ck, cl in CONSTANT_CANDIDATES:
        vals = set(str(t.get(ck)) for t in trades if t.get(ck) is not None)
        constants.append({"label": cl, "values": sorted(vals), "constant": len(vals) <= 1})
    variables = [build_variable(closed, k, l, fn, h) for (k, l, fn, h) in VARIABLES]
    variables = [v for v in variables if v["n_buckets"] >= 2]  # drop single-bucket vars
    ranking = sorted(variables, key=lambda v: v["spread_wr"], reverse=True)
    ts_all = [parse_ts(t.get("entry_timestamp")) for t in closed]
    ts_all = [x for x in ts_all if x]
    return {
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "n_logged": len(trades),
        "n_closed": len(closed),
        "n_open": len(trades) - len(closed),
        "overall": overall,
        "avg_hold": (round(sum(holds) / len(holds), 2) if holds else None),
        "date_min": (min(ts_all).strftime("%Y-%m-%d") if ts_all else None),
        "date_max": (max(ts_all).strftime("%Y-%m-%d") if ts_all else None),
        "constants": constants,
        "variables": variables,
        "ranking": [{"key": v["key"], "label": v["label"], "spread_wr": v["spread_wr"],
                     "spread_ex": v["spread_ex"], "best_bucket": v["best_bucket"],
                     "best_wr": v["best_wr"], "best_n": v["best_n"],
                     "usable_buckets": v["usable_buckets"]} for v in ranking],
        "closed_trades": [{
            "entry": (t.get("entry_timestamp") or "")[:19].replace("T", " "),
            "side": t.get("side"), "strike": t.get("strike"),
            "vix": t.get("entry_vix"), "z": round(t["entry_zscore"], 2) if isinstance(t.get("entry_zscore"), (int, float)) else None,
            "prem": round(t["entry_premium"], 3) if isinstance(t.get("entry_premium"), (int, float)) else None,
            "hold": round(t["held_min"], 1) if isinstance(t.get("held_min"), (int, float)) else None,
            "pnl": round(t["premium_pnl"], 3), "win": t["premium_pnl"] > 0,
            "reason": reason_category(t),
        } for t in closed],
    }


# --------------------------------------------------------------------------- #
# HTML rendering (self-contained, no CDN)
# --------------------------------------------------------------------------- #
def render_html(payload):
    data_json = json.dumps(payload)
    return r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ATHENA - Trade Variable Lab</title>
<style>
  :root{
    --bg:#0b0f14; --panel:#131a23; --panel2:#0f151d; --ink:#e6edf3; --mut:#8b9bb0;
    --line:#243140; --grn:#3fb950; --red:#f85149; --amb:#d29922; --acc:#58a6ff;
    --bar:#1f6feb;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font:14px/1.5 ui-sans-serif,system-ui,Segoe UI,Roboto,Helvetica,Arial}
  .wrap{max-width:1080px;margin:0 auto;padding:24px 20px 60px}
  h1{font:600 22px/1.2 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;margin:0 0 2px;letter-spacing:.5px}
  .sub{color:var(--mut);font-size:12px;margin-bottom:18px}
  .banner{border:1px solid var(--amb);background:rgba(210,153,34,.10);color:#f0d28a;
          border-radius:10px;padding:12px 14px;margin:0 0 18px;font-size:13px}
  .banner b{color:#ffd874}
  .cards{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin:0 0 22px}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}
  .card .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.6px}
  .card .v{font:600 20px/1.1 ui-monospace,monospace;margin-top:6px}
  @media(max-width:820px){.cards{grid-template-columns:repeat(3,1fr)}}
  h2{font:600 13px/1 ui-monospace,monospace;text-transform:uppercase;letter-spacing:1px;
     color:var(--mut);margin:26px 0 10px;border-bottom:1px solid var(--line);padding-bottom:8px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:right;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
  th:first-child,td:first-child{text-align:left}
  th{color:var(--mut);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.5px}
  tbody tr:hover{background:rgba(88,166,255,.06)}
  .pos{color:var(--grn)} .neg{color:var(--red)} .mut{color:var(--mut)}
  .thin{opacity:.55}
  .pill{display:inline-block;font-size:10px;padding:1px 6px;border-radius:20px;border:1px solid var(--line);color:var(--mut);margin-left:6px}
  .tabs{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px}
  .tab{background:var(--panel2);border:1px solid var(--line);color:var(--mut);border-radius:8px;
       padding:7px 11px;cursor:pointer;font-size:12px;font-family:ui-monospace,monospace}
  .tab:hover{color:var(--ink)}
  .tab.on{background:var(--bar);border-color:var(--bar);color:#fff}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
  .bar-cell{position:relative;min-width:120px}
  .barwrap{display:flex;align-items:center;gap:8px}
  .bartrack{flex:1;height:9px;background:#0a0e13;border-radius:6px;overflow:hidden;border:1px solid var(--line)}
  .barfill{height:100%;background:linear-gradient(90deg,#1f6feb,#58a6ff)}
  .small{font-size:11px;color:var(--mut)}
  .foot{color:var(--mut);font-size:11px;margin-top:28px;border-top:1px solid var(--line);padding-top:12px}
  .none{color:var(--mut);font-style:italic;padding:14px 0}
  code{background:#0a0e13;border:1px solid var(--line);border-radius:5px;padding:1px 5px;font-size:12px}
</style></head>
<body><div class="wrap">
  <h1>ATHENA &middot; Trade Variable Lab</h1>
  <div class="sub" id="sub"></div>
  <div class="banner" id="banner"></div>
  <div class="cards" id="cards"></div>

  <h2>Which variable separates winners? <span class="small" style="text-transform:none;letter-spacing:0">(exploratory ranking by win-rate spread)</span></h2>
  <div id="ranking"></div>

  <h2>Drill into a variable</h2>
  <div class="tabs" id="tabs"></div>
  <div class="panel" id="vpanel"></div>

  <h2>Constants in this dataset</h2>
  <div id="constants" class="small"></div>

  <h2>Closed trades</h2>
  <div id="raw"></div>

  <div class="foot" id="foot"></div>
</div>
<script>
const DATA = __DATA__;

const fmtPF = s => s.pf===null ? '&mdash;' : (s.pf_inf ? '&infin;' : s.pf.toFixed(2));
const money = v => (v>=0?'+':'−') + '$' + Math.abs(v).toFixed(3);
const cls = v => v>0?'pos':(v<0?'neg':'mut');

function el(tag, html){ const e=document.createElement(tag); if(html!=null) e.innerHTML=html; return e; }

/* header + cards */
(function(){
  document.getElementById('sub').textContent =
    `generated ${DATA.generated}  •  ${DATA.date_min||'?'} → ${DATA.date_max||'?'}`;
  const o = DATA.overall || {n:0,win_rate:0,pf:null,expectancy:0,total:0,pf_inf:false};
  const cards = [
    ['Closed', DATA.n_closed],
    ['Win rate', o.n? o.win_rate.toFixed(1)+'%':'—'],
    ['Profit factor', o.n? fmtPF(o):'—'],
    ['Expectancy', o.n? money(o.expectancy):'—'],
    ['Total P&L', o.n? money(o.total):'—'],
    ['Avg hold', DATA.avg_hold!=null? DATA.avg_hold+'m':'—'],
  ];
  const wrap = document.getElementById('cards');
  cards.forEach(([k,v],i)=>{
    const c=el('div'); c.className='card';
    let vh = `<div class="v">${v}</div>`;
    if(i===4 && o.n) vh = `<div class="v ${cls(o.total)}">${v}</div>`;
    if(i===3 && o.n) vh = `<div class="v ${cls(o.expectancy)}">${v}</div>`;
    c.innerHTML = `<div class="k">${k}</div>${vh}`;
    wrap.appendChild(c);
  });
  const b=document.getElementById('banner');
  const sig = DATA.n_closed>=100 && (DATA.overall && DATA.overall.wins>=20);
  b.innerHTML = `<b>Read as directional, not significant.</b> `+
    `${DATA.n_logged} trades logged, <b>${DATA.n_closed} closed</b> (with an exit), `+
    `${DATA.n_open} still open / no exit recorded. `+
    `Closed winners: <b>${DATA.overall? DATA.overall.wins:0}</b>. `+
    (sig? '' : `Buckets with n &lt; ${5} are dimmed &mdash; too few to trust. `)+
    `The lab gets meaningful as closed trades accumulate (aim for 100+).`;
})();

/* ranking */
(function(){
  const r=DATA.ranking;
  if(!r.length){ document.getElementById('ranking').innerHTML='<div class="none">Not enough variation yet.</div>'; return; }
  let h='<table><thead><tr><th>Variable</th><th>Best bucket</th><th>Best win%</th><th>n</th>'
       +'<th>Win% spread</th><th>Exp. spread</th><th>Usable buckets</th></tr></thead><tbody>';
  r.forEach(v=>{
    h+=`<tr><td>${v.label}</td><td>${v.best_bucket??'—'}</td>`
      +`<td>${v.best_wr!=null?v.best_wr.toFixed(1)+'%':'—'}</td>`
      +`<td class="mut">${v.best_n??'—'}</td>`
      +`<td>${v.spread_wr.toFixed(1)}</td>`
      +`<td class="${cls(v.spread_ex)}">${money(v.spread_ex)}</td>`
      +`<td class="mut">${v.usable_buckets}</td></tr>`;
  });
  h+='</tbody></table><div class="small" style="margin-top:8px">Spread = best bucket minus worst bucket, over buckets with n&ge;3. Higher spread = the variable discriminates more (but watch the n).</div>';
  document.getElementById('ranking').innerHTML=h;
})();

/* variable tabs */
(function(){
  const tabs=document.getElementById('tabs'); const panel=document.getElementById('vpanel');
  function renderVar(v){
    if(!v.buckets.length){ panel.innerHTML='<div class="none">No data.</div>'; return; }
    const maxWR=Math.max(...v.buckets.map(b=>b.win_rate),1);
    let h='<table><thead><tr><th>'+v.label+'</th><th>n</th><th>Win rate</th>'
         +'<th>Profit factor</th><th>Expectancy</th><th>Total P&L</th></tr></thead><tbody>';
    v.buckets.forEach(b=>{
      const w=Math.max(2,(b.win_rate/maxWR)*100);
      h+=`<tr class="${b.thin?'thin':''}">`
        +`<td>${b.bucket}${b.thin?'<span class="pill">thin</span>':''}</td>`
        +`<td class="mut">${b.n}</td>`
        +`<td><div class="barwrap"><div class="bartrack"><div class="barfill" style="width:${w}%"></div></div>`
        +`<span>${b.win_rate.toFixed(1)}%</span></div></td>`
        +`<td>${fmtPF(b)}</td>`
        +`<td class="${cls(b.expectancy)}">${money(b.expectancy)}</td>`
        +`<td class="${cls(b.total)}">${money(b.total)}</td></tr>`;
    });
    h+='</tbody></table>';
    panel.innerHTML=h;
  }
  DATA.variables.forEach((v,i)=>{
    const t=el('div', v.label); t.className='tab'+(i===0?' on':'');
    t.onclick=()=>{ document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));
                    t.classList.add('on'); renderVar(v); };
    tabs.appendChild(t);
  });
  if(DATA.variables.length) renderVar(DATA.variables[0]);
  else panel.innerHTML='<div class="none">No variables with enough variation yet.</div>';
})();

/* constants */
(function(){
  const c=DATA.constants.map(x=>{
    const v=x.values.join(', ')||'—';
    return x.constant
      ? `<code>${x.label}</code> is constant: <b>${v}</b> &mdash; can't be an analysis variable here.`
      : `<code>${x.label}</code>: ${v}`;
  }).join('<br>');
  document.getElementById('constants').innerHTML=c||'<span class="none">none</span>';
})();

/* raw */
(function(){
  const rows=DATA.closed_trades;
  if(!rows.length){ document.getElementById('raw').innerHTML='<div class="none">No closed trades.</div>'; return; }
  let h='<table><thead><tr><th>Entry</th><th>Side</th><th>Strike</th><th>VIX</th><th>z</th>'
       +'<th>Prem</th><th>Hold</th><th>Reason</th><th>P&L</th></tr></thead><tbody>';
  rows.forEach(t=>{
    h+=`<tr><td>${t.entry}</td><td>${t.side}</td><td>${t.strike}</td><td>${t.vix}</td>`
      +`<td>${t.z??''}</td><td>${t.prem??''}</td><td>${t.hold??''}</td><td class="mut">${t.reason}</td>`
      +`<td class="${t.win?'pos':'neg'}">${money(t.pnl)}</td></tr>`;
  });
  h+='</tbody></table>';
  document.getElementById('raw').innerHTML=h;
})();

document.getElementById('foot').innerHTML =
  'ATHENA Trade Variable Lab &middot; win = premium_pnl &gt; 0 &middot; PF = gross profit / gross loss &middot; '
  +'expectancy = mean premium_pnl &middot; closed = exit recorded. Re-run <code>ANALYZE_TRADES.bat</code> to refresh.';
</script>
</body></html>""".replace("__DATA__", data_json)


# --------------------------------------------------------------------------- #
def main():
    here = os.path.dirname(os.path.abspath(__file__))
    base = os.path.dirname(here)  # repo root (brain/ -> root)
    ap = argparse.ArgumentParser()
    ap.add_argument("data", nargs="?", default=os.path.join(base, "vix_trades.json"))
    ap.add_argument("--out", default=os.path.join(base, "reports", "trade_variable_dashboard.html"))
    args = ap.parse_args()

    trades = load_trades(args.data)
    payload = analyze(trades)
    html = render_html(payload)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(html)

    o = payload["overall"] or {}
    print("Trade Variable Lab")
    print("  input   :", args.data)
    print("  output  :", args.out)
    print("  logged  :", payload["n_logged"], "| closed:", payload["n_closed"], "| open:", payload["n_open"])
    if o:
        pf = "inf" if o.get("pf_inf") else o.get("pf")
        print(f"  overall : win {o['win_rate']:.1f}%  PF {pf}  exp ${o['expectancy']:.4f}  total ${o['total']:.4f}")
    print("  variables:", ", ".join(v["label"] for v in payload["variables"]) or "(none)")


if __name__ == "__main__":
    main()
