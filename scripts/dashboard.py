#!/usr/bin/env python3
"""evolve dashboard: a local app over ~/.evolve/evolve.db.

Overview with estimated value, trends by day / week / month, every account's ranked items with full evidence,
run history, and a log of everything evolve has done. Standard-library HTTP server bound to 127.0.0.1 only, with a
random per-run token in every URL, like serve.py. Nothing is hosted and nothing is fetched from the internet.

Accounts are walls here too: the all-accounts pages show counts and hours only. Titles, quotes and commands appear
only on an account's own pages.

  uv run python scripts/dashboard.py --open            # sync the database, serve, open the browser
  uv run python scripts/dashboard.py --dry-run --open  # decisions are accepted but nothing is written
"""

from __future__ import annotations

import argparse
import html
import json
import secrets
import sqlite3
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import decisions as dec
import evolve_db as edb
from evolve_config import evolve_home, load_config

MAX_BODY = 10_000
GRAINS = {"day": "Daily", "week": "Weekly", "month": "Monthly"}
METRICS = {
    "active_h": ("Active hours", "h"),
    "sessions": ("Sessions", ""),
    "signals": ("Friction signals", ""),
    "spend": ("Model spend", "$"),
}
KIND_NAMES = {
    "rule": "Rule",
    "rule_fix": "Rule fix",
    "skill_new": "New skill",
    "skill_fix": "Skill fix",
    "automation": "Automation",
}
E = html.escape


# ---------------------------------------------------------------- formatting helpers


def h(v: float | None) -> str:
    if v is None:
        return "–"
    return f"{v:.2f} h" if v < 10 else f"{v:.1f} h"


def usd(v: float | None) -> str:
    if v is None:
        return "–"
    return f"${v:,.0f}" if v >= 100 else f"${v:,.2f}"


def when(ts: str | None) -> str:
    if not ts:
        return "–"
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return E(ts)
    if d.tzinfo:
        d = d.astimezone()
    return d.strftime("%a %-d %b %Y, %-I:%M %p")


def bar(frac: float) -> str:
    return f'<span class="bar"><b style="width:{max(0, min(1, frac)) * 100:.1f}%"></b></span>'


def chart(rows: list[dict], metric: str, link=None) -> str:
    """Inline SVG column chart. Every column has a title tooltip and, if `link` is given, is clickable."""
    if not rows:
        return '<p class="muted">No data for this view yet.</p>'
    label, unit = METRICS[metric]
    vals = [float(r.get(metric) or 0) for r in rows]
    top = max(vals) or 1
    w, ht, pad = 720, 200, 44
    bw = (w - pad) / len(rows)
    out = [f'<svg class="chart" viewBox="0 0 {w} {ht + 34}" role="img" aria-label="{E(label)} per period">']
    for frac in (0.5, 1):
        y = ht - (ht - 10) * frac
        out.append(f'<line x1="{pad}" x2="{w}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>')
        out.append(f'<text x="{pad - 4}" y="{y + 4:.1f}" class="axis" text-anchor="end">{fmt_metric(top * frac, unit)}</text>')
    step = max(1, len(rows) // 8)
    for i, (r, v) in enumerate(zip(rows, vals, strict=True)):
        x = pad + i * bw + bw * 0.15
        bh = (ht - 10) * v / top
        tip = f"{r['period']}: {fmt_metric(v, unit)} {label.lower()}"
        rect = f'<rect x="{x:.1f}" y="{ht - bh:.1f}" width="{bw * 0.7:.1f}" height="{max(bh, 1):.1f}" rx="2"><title>{E(tip)}</title></rect>'
        out.append(f'<a href="{link(r)}">{rect}</a>' if link else rect)
        if i % step == 0:
            out.append(
                f'<text x="{x + bw * 0.35:.1f}" y="{ht + 16}" class="axis" text-anchor="middle">{E(short_period(r["period"]))}</text>'
            )
    out.append(f'<line x1="{pad}" x2="{w}" y1="{ht}" y2="{ht}" class="base"/></svg>')
    return "".join(out)


def fmt_metric(v: float, unit: str) -> str:
    if unit == "$":
        return f"${v:,.2f}" if v < 100 else f"${v:,.0f}"
    if unit == "h":
        return f"{v:.1f}h"
    return f"{v:.0f}"


def short_period(p: str) -> str:
    try:
        if len(p) == 7:
            return datetime.strptime(p, "%Y-%m").strftime("%b %Y")
        return datetime.strptime(p, "%Y-%m-%d").strftime("%-d %b")
    except ValueError:
        return p


# ---------------------------------------------------------------- page shell

CSS = """
:root{color-scheme:light;--bg:#f6f8f7;--card:#ffffff;--ink:#16201d;--muted:#56625d;--line:#dce2df;--accent:#0f766e;
--accent-ink:#ffffff;--track:#e3e9e6;--warn:#a34a06;--good:#15803d;--bad:#b91c1c;--code:#ecf0ee;--amber:#d97706}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--bg:#0e1412;--card:#161e1b;--ink:#e6ece9;
--muted:#9aa7a2;--line:#27322e;--accent:#2dd4bf;--accent-ink:#06201c;--track:#232e2a;--warn:#f59e0b;--good:#4ade80;
--bad:#f87171;--code:#1d2824;--amber:#f59e0b}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#0e1412;--card:#161e1b;--ink:#e6ece9;--muted:#9aa7a2;--line:#27322e;
--accent:#2dd4bf;--accent-ink:#06201c;--track:#232e2a;--warn:#f59e0b;--good:#4ade80;--bad:#f87171;--code:#1d2824;--amber:#f59e0b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line)}
.top{max-width:1180px;margin:0 auto;padding:10px 20px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.brand{font-weight:700;color:var(--ink);font-size:16px}
nav{display:flex;gap:4px;flex-wrap:wrap}
nav a{color:var(--muted);padding:5px 10px;border-radius:8px;font-size:14px}
nav a:hover{background:var(--code);color:var(--ink);text-decoration:none}
nav a[aria-current]{background:var(--code);color:var(--ink);font-weight:600}
main{max-width:1180px;margin:0 auto;padding:22px 20px 60px;display:grid;grid-template-columns:minmax(0,1fr);gap:22px}
main>*,.grid2>*,.tiles>*{min-width:0}
h1{font-size:26px;letter-spacing:-.02em;margin:0;line-height:1.2}h2{font-size:18px;margin:0 0 10px}
.muted{color:var(--muted)}.small{font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(200px,100%),1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;display:grid;gap:2px}
.tile .v{font-size:24px;font-weight:700;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.tile .l{font-size:13px;color:var(--muted)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{display:inline-block;padding:4px 10px;border-radius:99px;border:1px solid var(--line);color:var(--muted);font-size:13px;background:var(--card)}
a.pill:hover{color:var(--ink);text-decoration:none;border-color:var(--muted)}
.pill[aria-current]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;font-weight:600;color:var(--muted);font-size:12.5px;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th a{color:inherit}
td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
tr.click{cursor:pointer}tr.click:hover td{background:var(--code)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
code{background:var(--code);padding:1px 5px;border-radius:5px}
.bar{display:inline-block;width:90px;height:7px;border-radius:99px;background:var(--track);overflow:hidden;vertical-align:middle}
.bar b{display:block;height:100%;background:var(--amber);border-radius:99px}
.chart{width:100%;height:auto;display:block}
.chart rect{fill:var(--accent)}.chart a:hover rect{fill:var(--amber)}
.chart .grid{stroke:var(--line);stroke-dasharray:3 4}.chart .base{stroke:var(--muted)}
.chart .axis{fill:var(--muted);font-size:11px}
.tag{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;background:var(--code);color:var(--muted);white-space:nowrap}
.tag.accept{background:color-mix(in srgb,var(--good) 18%,transparent);color:var(--good)}
.tag.reject{background:color-mix(in srgb,var(--bad) 15%,transparent);color:var(--bad)}
.tag.later{background:color-mix(in srgb,var(--warn) 15%,transparent);color:var(--warn)}
.tag.applied{background:var(--accent);color:var(--accent-ink)}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:16px}
dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:6px 14px;margin:0}dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
section.card{overflow-x:auto}
.quote{border-left:3px solid var(--amber);padding:6px 12px;margin:8px 0;background:var(--code);border-radius:0 8px 8px 0;font-size:14px;white-space:pre-wrap;overflow-wrap:anywhere}
.cmd{display:flex;gap:8px;align-items:center;margin:6px 0}
.cmd code{flex:1;overflow-x:auto;white-space:nowrap;padding:6px 8px}
button,.btn{font:inherit;font-size:14px;padding:6px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer;
transition:border-color .15s ease,transform .12s ease}
button:hover{border-color:var(--muted)}button:active{transform:scale(.97)}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
input,select{font:inherit;font-size:14px;padding:6px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--ink);color:var(--bg);padding:8px 16px;border-radius:10px;
font-size:14px;opacity:0;transition:opacity .2s ease;pointer-events:none}.toast.on{opacity:1}
@media (max-width:640px){main{padding:16px 16px 48px}.top{padding:8px 16px}h1{font-size:22px}.hide-sm{display:none}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
"""

JS = """
const T=document.body.dataset.base;
function toast(m){const t=document.getElementById('toast');t.textContent=m;t.classList.add('on');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('on'),2200)}
document.addEventListener('click',async e=>{
  const c=e.target.closest('[data-copy]');
  if(c){try{await navigator.clipboard.writeText(c.dataset.copy);toast('Copied')}catch(_){toast('Copy failed: select the text instead')}return}
  const d=e.target.closest('[data-decide]');
  if(d){const note=(document.getElementById('note')||{}).value||'';
    const r=await fetch(T+'decide',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({item_id:d.dataset.item,account:d.dataset.account,decision:d.dataset.decide,note})});
    const j=await r.json();if(!r.ok){toast(j.error||'Failed');return}
    toast((j.dry_run?'Dry run: would record ':'Recorded ')+j.decision);if(!j.dry_run)setTimeout(()=>location.reload(),600);return}
  const row=e.target.closest('tr[data-href]');
  if(row&&!e.target.closest('a,button')){location.href=row.dataset.href}
});
"""


class Ctx:
    def __init__(self, home: Path, cfg: dict, con: sqlite3.Connection, base: str, dry_run: bool):
        self.home, self.cfg, self.con, self.base, self.dry_run = home, cfg, con, base, dry_run
        self.rate = ((cfg.get("value") or {}).get("hourly_rate_usd")) or None
        self.accounts = [r[0] for r in con.execute("SELECT DISTINCT account FROM sessions WHERE account IS NOT NULL ORDER BY 1")]
        self.item_accounts = {r[0] for r in con.execute("SELECT DISTINCT account FROM items")}

    def url(self, path: str = "", **q) -> str:
        q = {k: v for k, v in q.items() if v not in (None, "")}
        return self.base + path + (("?" + urlencode(q)) if q else "")


def page(ctx: Ctx, title: str, body: str, current: str = "") -> bytes:
    links = [("", "Overview"), ("runs", "Runs"), ("log", "Log")] + [(f"a/{a}", a) for a in ctx.accounts if a in ctx.item_accounts]
    nav = "".join(f'<a href="{ctx.url(p)}"{" aria-current=page" if p == current else ""}>{E(n)}</a>' for p, n in links)
    dry = '<span class="tag later">dry run: nothing is written</span>' if ctx.dry_run else ""
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)} · evolve</title><style>{CSS}</style></head><body data-base="{ctx.base}">
<header><div class="top"><a class="brand" href="{ctx.url()}">evolve</a><nav>{nav}</nav>{dry}</div></header>
<main>{body}</main><div id="toast" class="toast" role="status" aria-live="polite"></div><script>{JS}</script></body></html>"""
    return doc.encode()


def grain_pills(ctx: Ctx, path: str, grain: str, metric: str, **extra) -> str:
    g = "".join(
        f'<a class="pill" href="{ctx.url(path, grain=k, metric=metric, **extra)}"{" aria-current=true" if k == grain else ""}>{v}</a>'
        for k, v in GRAINS.items()
    )
    m = "".join(
        f'<a class="pill" href="{ctx.url(path, grain=grain, metric=k, **extra)}"{" aria-current=true" if k == metric else ""}>{v[0]}</a>'
        for k, v in METRICS.items()
        if not (k == "spend" and path.startswith("a/"))
    )
    return f'<div class="row">{g}<span class="muted small" style="margin:0 6px">·</span>{m}</div>'


def value_tiles(v: dict) -> str:
    def tile(val: str, label: str, sub: str = "") -> str:
        return f'<div class="tile"><span class="v">{val}</span><span class="l">{label}</span>{f"<span class=small>{sub}</span>" if sub else ""}</div>'

    rate = v["rate"]
    note = f"at ${rate:,.0f}/hour" if rate else "set value.hourly_rate_usd for dollars"
    return (
        '<div class="tiles">'
        + "".join(
            [
                tile(
                    h(v["potential_h_wk"]) + "/wk",
                    "Waiting for your decision",
                    f"{usd(v['potential_usd_month'])}/month {note}" if rate else note,
                ),
                tile(
                    h(v["accepted_h_wk"]) + "/wk",
                    "Accepted, not yet applied",
                    f"{usd(v['accepted_usd_month'])}/month" if rate else "",
                ),
                tile(h(v["live_h_wk"]) + "/wk", "Applied and working", f"{usd(v['live_usd_month'])}/month" if rate else ""),
                tile(
                    h(v["realised_h"]),
                    "Saved so far (estimated)",
                    f"{usd(v['realised_usd'])} since each fix was applied" if rate else "",
                ),
            ]
        )
        + "</div>"
    )


# ---------------------------------------------------------------- pages


def overview(ctx: Ctx, q: dict) -> bytes:
    con = ctx.con
    grain = q.get("grain", "week") if q.get("grain") in GRAINS else "week"
    metric = q.get("metric") if q.get("metric") in METRICS else "active_h"
    v = edb.value(con, ctx.rate)
    rows = edb.series(con, grain)
    totals = con.execute("SELECT COUNT(*) n, SUM(active_s)/3600.0 ah FROM sessions").fetchone()
    spend = con.execute("SELECT SUM(label_usd + report_usd) FROM runs").fetchone()[0] or 0
    latest = v["report"]
    acc_rows = []
    decs = edb.latest_decisions(con)
    for a in ctx.accounts:
        s = con.execute(
            "SELECT COUNT(*) n, SUM(active_s)/3600.0 ah, MAX(started_at) last FROM sessions WHERE account=?", (a,)
        ).fetchone()
        its = con.execute(
            "SELECT id, hours_per_week FROM items WHERE report=? AND account=? AND bucket='items'", (latest, a)
        ).fetchall()
        hrs = sum(float(i["hours_per_week"] or 0) for i in its)
        und = sum(1 for i in its if (decs.get(i["id"]) or {}).get("decision") in (None, "later"))
        acc_rows.append((a, s["n"], s["ah"] or 0, len(its), und, hrs, s["last"]))
    top = max([r[5] for r in acc_rows] or [1]) or 1
    trs = "".join(
        f'<tr class="click" data-href="{ctx.url("a/" + a) if a in ctx.item_accounts else ""}">'
        f"<td>{f'<a href={chr(34)}{ctx.url("a/" + a)}{chr(34)}>{E(a)}</a>' if a in ctx.item_accounts else E(a)}</td>"
        f'<td class="num">{n}</td><td class="num hide-sm">{ah:.1f}</td><td class="num">{it}</td><td class="num">{und}</td>'
        f'<td class="num">{bar(hrs / top)} {h(hrs)}</td><td class="hide-sm small muted">{when(last)}</td></tr>'
        for a, n, ah, it, und, hrs, last in acc_rows
    )
    runs = con.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 5").fetchall()
    run_rows = "".join(
        f'<tr class="click" data-href="{ctx.url("runs/" + r["run_id"])}"><td><a href="{ctx.url("runs/" + r["run_id"])}">{when(r["started_at"])}</a></td>'
        f'<td class="num">{r["sessions"] if r["sessions"] is not None else "–"}</td>'
        f'<td class="num">{usd((r["label_usd"] or 0) + (r["report_usd"] or 0))}</td></tr>'
        for r in runs
    )
    evs = con.execute("SELECT * FROM events ORDER BY at DESC LIMIT 8").fetchall()
    synced = (con.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone() or [None])[0]
    body = f"""
<div><h1>{h(v["potential_h_wk"])} a week waiting for your decision</h1>
<p class="muted">Latest report {E(latest or "none yet")}. {totals["n"]} sessions read, {(totals["ah"] or 0):.0f} active hours, {usd(spend)} model spend so far.
Database synced {when(synced)}.</p></div>
{value_tiles(v)}
<section class="card"><div class="row" style="justify-content:space-between;margin-bottom:8px"><h2 style="margin:0">{METRICS[metric][0]}, {GRAINS[grain].lower()}</h2>{grain_pills(ctx, "", grain, metric)}</div>
{chart(rows, metric, lambda r: ctx.url("log", period=r["period"], grain=grain))}
<p class="small muted">Click a column to see what happened in that period. Friction signals count each detected signal once per session it touched.</p></section>
<section class="card"><h2>Accounts</h2><p class="small muted">Counts and hours only on this page. Open an account to see its items.</p>
<div class="table-wrap"><table><thead><tr><th>Account</th><th class="num">Sessions</th><th class="num hide-sm">Active h</th><th class="num">Items</th>
<th class="num">Undecided</th><th class="num">Hours a week</th><th class="hide-sm">Last session</th></tr></thead><tbody>{trs}</tbody></table></div></section>
<div class="grid2"><section class="card"><h2>Recent runs</h2><table><thead><tr><th>When</th><th class="num">Sessions</th><th class="num">Spend</th></tr></thead>
<tbody>{run_rows}</tbody></table><p class="small"><a href="{ctx.url("runs")}">All runs</a></p></section>
<section class="card"><h2>Latest activity</h2>{event_list(ctx, evs, walls=True)}<p class="small"><a href="{ctx.url("log")}">Full log</a></p></section></div>
"""
    return page(ctx, "Overview", body, "")


def event_list(ctx: Ctx, evs, walls: bool) -> str:
    if not evs:
        return '<p class="muted">Nothing logged yet.</p>'
    li = []
    for e in evs:
        summ = e["summary"] or ""
        if walls and e["account"]:  # no item titles from an account on a page every account can see
            summ = f"{e['kind'].split('.', 1)[-1].capitalize()} on an item in {e['account']}"
            link = ctx.url(f"a/{e['account']}/item/{e['ref']}") if e["ref"] else ctx.url(f"a/{e['account']}")
            summ = f'<a href="{link}">{E(summ)}</a>'
        else:
            summ = E(summ)
        li.append(
            f'<tr><td class="small muted" style="white-space:nowrap">{when(e["at"])}</td><td><span class="tag">{E(e["kind"])}</span></td><td>{summ}</td></tr>'
        )
    return f'<div class="table-wrap"><table><tbody>{"".join(li)}</tbody></table></div>'


def status_of(d: dict | None) -> str:
    if not d:
        return "undecided"
    if d.get("applied_at") and not d.get("reverted_at"):
        return "applied"
    return d.get("decision") or "undecided"


def account_page(ctx: Ctx, account: str, q: dict) -> bytes:
    con = ctx.con
    grain = q.get("grain", "week") if q.get("grain") in GRAINS else "week"
    metric = q.get("metric") if q.get("metric") in ("active_h", "sessions", "signals") else "active_h"
    report = q.get("report") or con.execute("SELECT MAX(report) FROM items WHERE account=?", (account,)).fetchone()[0]
    reports = [r[0] for r in con.execute("SELECT DISTINCT report FROM items WHERE account=? ORDER BY 1 DESC", (account,))]
    kind, status, section, sort = q.get("kind", ""), q.get("status", ""), q.get("section", ""), q.get("sort", "hours")
    decs = edb.latest_decisions(con)
    items = con.execute("SELECT * FROM items WHERE account=? AND report=? AND bucket='items'", (account, report)).fetchall()
    rows = []
    for it in items:
        st = status_of(decs.get(it["id"]))
        if (kind and it["kind"] != kind) or (status and st != status) or (section and it["section"] != section):
            continue
        rows.append((it, st))
    keyf = {
        "hours": lambda r: -(r[0]["hours_per_week"] or 0),
        "confidence": lambda r: -(r[0]["confidence"] or 0),
        "count": lambda r: -(r[0]["count"] or 0),
        "title": lambda r: (r[0]["title"] or "").lower(),
    }.get(sort, lambda r: -(r[0]["hours_per_week"] or 0))
    rows.sort(key=keyf)
    top = max([r[0]["hours_per_week"] or 0 for r in rows] or [1]) or 1
    base_q = {"report": report, "kind": kind, "status": status, "section": section}

    def th(label: str, key: str, cls: str = "") -> str:
        return f'<th class="{cls}"><a href="{ctx.url("a/" + account, **base_q, sort=key)}">{label}{" ↓" if sort == key else ""}</a></th>'

    trs = "".join(
        f'<tr class="click" data-href="{ctx.url(f"a/{account}/item/{it['id']}", report=report)}">'
        f'<td><a href="{ctx.url(f"a/{account}/item/{it['id']}", report=report)}">{E(it["title"] or it["id"])}</a>'
        f'<div class="small muted">{E(it["section"] or "")}</div></td>'
        f'<td><span class="tag">{E(KIND_NAMES.get(it["kind"], it["kind"] or ""))}</span></td>'
        f'<td><span class="tag {st}">{st}</span></td>'
        f'<td class="num hide-sm">{it["count"] or 0}</td><td class="num hide-sm">{(it["confidence"] or 0):.0%}</td>'
        f'<td class="num">{bar((it["hours_per_week"] or 0) / top)} {h(it["hours_per_week"])}</td>'
        f'<td class="num hide-sm">{usd((it["hours_per_week"] or 0) * ctx.rate * 52 / 12) if ctx.rate else "–"}</td></tr>'
        for it, st in rows
    )

    def sel(name: str, opts: list[tuple[str, str]], cur: str) -> str:
        o = "".join(f'<option value="{E(k)}"{" selected" if k == cur else ""}>{E(v)}</option>' for k, v in opts)
        return f'<select name="{name}" onchange="this.form.submit()">{o}</select>'

    sections = sorted({i["section"] for i in items if i["section"]})
    form = f"""<form class="row" method="get" action="{ctx.url("a/" + account)}">
{sel("report", [(r, f"Report {r}") for r in reports], report or "")}
{sel("kind", [("", "All kinds")] + list(KIND_NAMES.items()), kind)}
{sel("status", [("", "Any status")] + [(s, s.capitalize()) for s in ("undecided", "accept", "reject", "later", "applied")], status)}
{sel("section", [("", "All sections")] + [(s, s) for s in sections], section)}
<input type="hidden" name="sort" value="{E(sort)}"></form>"""
    v = edb.value(con, ctx.rate, account)
    hist = con.execute(
        "SELECT date, items, hours, n_sessions, window_days FROM reports WHERE account=? ORDER BY date", (account,)
    ).fetchall()
    htop = max([r["hours"] or 0 for r in hist] or [1]) or 1
    hist_rows = "".join(
        f'<tr><td><a href="{ctx.url("a/" + account, report=r["date"])}">{r["date"]}</a></td><td class="num">{r["n_sessions"]}</td>'
        f'<td class="num hide-sm">{(r["window_days"] or 0):.1f}</td><td class="num">{r["items"]}</td><td class="num">{bar((r["hours"] or 0) / htop)} {h(r["hours"])}</td></tr>'
        for r in reversed(hist)
    )
    evs = con.execute("SELECT * FROM events WHERE account=? ORDER BY at DESC LIMIT 10", (account,)).fetchall()
    body = f"""
<div><h1>{E(account)}</h1><p class="muted">{len(items)} items in report {E(report or "–")}, worth about {h(sum((i["hours_per_week"] or 0) for i in items))} a week.</p></div>
{value_tiles(v)}
<section class="card"><div class="row" style="justify-content:space-between;margin-bottom:8px"><h2 style="margin:0">{METRICS[metric][0]}, {GRAINS[grain].lower()}</h2>
{grain_pills(ctx, "a/" + account, grain, metric)}</div>{chart(edb.series(con, grain, account), metric)}</section>
<section class="card"><div class="row" style="justify-content:space-between;margin-bottom:10px"><h2 style="margin:0">Items</h2>{form}</div>
<div class="table-wrap"><table><thead><tr>{th("Item", "title")}<th>Kind</th><th>Status</th>{th("Seen", "count", "num hide-sm")}
{th("Confidence", "confidence", "num hide-sm")}{th("Hours a week", "hours", "num")}<th class="num hide-sm">Per month</th></tr></thead>
<tbody>{trs or '<tr><td colspan="7" class="muted">No items match these filters.</td></tr>'}</tbody></table></div></section>
<div class="grid2"><section class="card"><h2>Report history</h2><table><thead><tr><th>Report</th><th class="num">Sessions</th><th class="num hide-sm">Days</th>
<th class="num">Items</th><th class="num">Hours a week</th></tr></thead><tbody>{hist_rows}</tbody></table></section>
<section class="card"><h2>Activity in {E(account)}</h2>{event_list(ctx, evs, walls=False)}<p class="small"><a href="{ctx.url("log", account=account)}">Full log for {E(account)}</a></p></section></div>
"""
    return page(ctx, account, body, "a/" + account)


def item_page(ctx: Ctx, account: str, item_id: str, q: dict) -> bytes | None:
    con = ctx.con
    rows = con.execute("SELECT * FROM items WHERE account=? AND id=? ORDER BY report DESC", (account, item_id)).fetchall()
    if not rows:
        return None
    cur = next((r for r in rows if r["report"] == q.get("report")), rows[0])
    it = json.loads(cur["json"])
    d = it.get("draft") or {}
    dstate = edb.latest_decisions(con).get(item_id)
    st = status_of(dstate)
    quotes = "".join(
        "".join(f'<div class="quote"><b>{E(p.get("who", ""))}:</b> {E(p.get("text", ""))}</div>' for p in qt.get("pair") or [])
        for qt in (it.get("quotes") or [])[:8]
    )
    cmds = "".join(
        f'<div class="cmd"><code>{E(c)}</code><button data-copy="{E(c)}">Copy</button></div>'
        for c in (it.get("resume_cmds") or [])[:10]
    )
    sigs = "".join(
        f'<tr><td><span class="tag">{E(s.get("type", ""))}</span></td><td class="mono small">{E(str(s.get("key", "")))[:80]}</td><td class="num">{s.get("count", 0)}</td></tr>'
        for s in (it.get("signals") or [])[:30]
    )
    facts = it.get("facts") or {}
    fact_rows = "".join(
        f"<dt>{E(k.replace('_', ' '))}</dt><dd class='mono small'>{E(json.dumps(v, ensure_ascii=False))[:300]}</dd>"
        for k, v in facts.items()
    )
    hist = "".join(
        f'<tr><td><a href="{ctx.url(f"a/{account}/item/{item_id}", report=r["report"])}">{r["report"]}</a></td><td>{E(r["bucket"])}</td>'
        f'<td class="num">{r["count"] or 0}</td><td class="num">{h(r["hours_per_week"])}</td></tr>'
        for r in rows
    )
    dlog = con.execute("SELECT * FROM decisions WHERE item_id=? ORDER BY seq", (item_id,)).fetchall()
    dl = (
        "".join(
            f'<tr><td class="small muted">{when(x["at"])}</td><td><span class="tag {E(x["decision"] or "")}">{E(x["event"] + (": " + x["decision"] if x["decision"] else ""))}</span></td>'
            f'<td class="small">{E(x["note"] or "")}</td><td class="small muted">{E(x["source"] or "")}</td></tr>'
            for x in dlog
        )
        or '<tr><td class="muted">No decisions yet.</td></tr>'
    )
    hw = cur["hours_per_week"] or 0
    cli = f"/evolve:decide {item_id} accept"
    buttons = (
        '<div class="row"><input id="note" placeholder="Note (optional)" style="flex:1;min-width:180px">'
        + "".join(
            f'<button class="{"primary" if c == "accept" else ""}" data-decide="{c}" data-item="{item_id}" data-account="{E(account)}">{c.capitalize()}</button>'
            for c in ("accept", "reject", "later")
        )
        + f'</div><p class="small muted">Accepting doesn\'t change anything yet. Apply it with <code>/evolve:apply</code>, which shows the diff first. Or run <code>{E(cli)}</code> <button data-copy="{E(cli)}">Copy</button></p>'
    )
    body = f"""
<p class="small"><a href="{ctx.url("a/" + account, report=cur["report"])}">← {E(account)}, report {cur["report"]}</a></p>
<div><div class="row"><span class="tag">{E(KIND_NAMES.get(cur["kind"], cur["kind"] or ""))}</span><span class="tag {st}">{st}</span><span class="tag">{E(cur["section"] or "")}</span></div>
<h1 style="margin-top:8px">{E(d.get("title") or cur["title"] or item_id)}</h1>
<p class="muted">{E(it.get("title") or "")} · <code>{E(item_id)}</code></p></div>
<div class="tiles">
<div class="tile"><span class="v">{h(hw)}</span><span class="l">a week, estimated</span></div>
<div class="tile"><span class="v">{usd(hw * ctx.rate * 52 / 12) if ctx.rate else "–"}</span><span class="l">a month{f" at ${ctx.rate:,.0f}/h" if ctx.rate else ""}</span></div>
<div class="tile"><span class="v">{it.get("count") or 0}×</span><span class="l">in {it.get("n_sessions") or 0} sessions over {it.get("n_days") or 0} days</span></div>
<div class="tile"><span class="v">{(cur["confidence"] or 0):.0%}</span><span class="l">confidence</span></div></div>
<section class="card"><h2>Decide</h2>{buttons}</section>
<div class="grid2">
<section class="card"><h2>The proposal</h2><dl>
{"".join(f"<dt>{E(lbl)}</dt><dd>{E(str(d[k]))}</dd>" for k, lbl in (("why", "Why"), ("workflow", "Today"), ("faster", "Faster"), ("build_path", "Build as"), ("effort_hours", "Effort (hours)")) if d.get(k) not in (None, ""))}
<dt>Formula</dt><dd class="small">{E(it.get("formula") or "–")}</dd>
<dt>Target</dt><dd class="mono small">{E(cur["target"] or "–")}</dd></dl>
{'<p class="small muted">Not drafted: below the drafting threshold or over budget.</p>' if not d else ""}</section>
<section class="card"><h2>How it was measured</h2><dl>{fact_rows or "<dt>–</dt><dd></dd>"}</dl></section></div>
<section class="card"><h2>Evidence</h2>{quotes or '<p class="muted">No quotes kept for this item.</p>'}</section>
<section class="card"><h2>Open the sessions</h2>{cmds or '<p class="muted">No session commands.</p>'}</section>
<div class="grid2"><section class="card"><h2>Signals</h2><div class="table-wrap"><table><thead><tr><th>Type</th><th>Key</th><th class="num">Count</th></tr></thead><tbody>{sigs}</tbody></table></div></section>
<section class="card"><h2>History</h2><table><thead><tr><th>Report</th><th>Listed as</th><th class="num">Seen</th><th class="num">Hours a week</th></tr></thead><tbody>{hist}</tbody></table>
<h2 style="margin-top:16px">Decisions</h2><div class="table-wrap"><table><tbody>{dl}</tbody></table></div></section></div>
"""
    return page(ctx, d.get("title") or cur["title"] or item_id, body, "a/" + account)


def runs_page(ctx: Ctx) -> bytes:
    rs = ctx.con.execute("SELECT * FROM runs ORDER BY started_at DESC").fetchall()
    trs = "".join(
        f'<tr class="click" data-href="{ctx.url("runs/" + r["run_id"])}"><td><a href="{ctx.url("runs/" + r["run_id"])}">{when(r["started_at"])}</a>'
        f'<div class="small muted mono">{E(r["run_id"])}</div></td><td class="hide-sm">{E(r["machine"] or "–")}</td>'
        f'<td class="num">{r["sessions"] if r["sessions"] is not None else "–"}</td><td class="num hide-sm">{r["redactions"] or 0:,}</td>'
        f'<td class="num">{usd(r["label_usd"])}</td><td class="num">{usd(r["report_usd"])}</td>'
        f"<td>{''.join(f'<span class=tag>{E(m)}</span> ' for m in json.loads(r['pull_failures_json'] or '{}')) or '–'}</td></tr>"
        for r in rs
    )
    total = sum((r["label_usd"] or 0) + (r["report_usd"] or 0) for r in rs)
    body = f"""<div><h1>Runs</h1><p class="muted">{len(rs)} runs, {usd(total)} model spend in total.</p></div>
<section class="card"><div class="table-wrap"><table><thead><tr><th>Started</th><th class="hide-sm">Machine</th><th class="num">Sessions</th>
<th class="num hide-sm">Redactions</th><th class="num">Labelling</th><th class="num">Drafting</th><th>Unreachable</th></tr></thead><tbody>{trs}</tbody></table></div></section>"""
    return page(ctx, "Runs", body, "runs")


def run_page(ctx: Ctx, run_id: str) -> bytes | None:
    r = ctx.con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not r:
        return None
    red = json.loads(r["redactions_json"] or "{}")
    top = max(red.values() or [1]) or 1
    red_rows = "".join(
        f'<tr><td>{E(k.replace("_", " "))}</td><td class="num">{bar(v / top)} {v:,}</td></tr>'
        for k, v in sorted(red.items(), key=lambda x: -x[1])
    )
    sig = ctx.con.execute(
        "SELECT account, type, COUNT(*) n, SUM(count) c FROM signals WHERE run_id=? GROUP BY 1,2 ORDER BY 1, 4 DESC", (run_id,)
    ).fetchall()
    sig_rows = "".join(
        f'<tr><td>{E(s["account"])}</td><td><span class="tag">{E(s["type"])}</span></td><td class="num">{s["n"]}</td><td class="num">{s["c"]}</td></tr>'
        for s in sig
    )
    fails = json.loads(r["pull_failures_json"] or "{}")
    body = f"""<p class="small"><a href="{ctx.url("runs")}">← Runs</a></p><div><h1>Run {when(r["started_at"])}</h1><p class="muted mono small">{E(run_id)}</p></div>
<div class="tiles"><div class="tile"><span class="v">{r["sessions"] if r["sessions"] is not None else "–"}</span><span class="l">sessions ingested</span></div>
<div class="tile"><span class="v">{r["unknown_sessions"] or 0}</span><span class="l">couldn't be placed in an account (counted, not read)</span></div>
<div class="tile"><span class="v">{(r["redactions"] or 0):,}</span><span class="l">secrets and personal details redacted</span></div>
<div class="tile"><span class="v">{usd((r["label_usd"] or 0) + (r["report_usd"] or 0))}</span><span class="l">model spend ({usd(r["label_usd"])} labelling, {usd(r["report_usd"])} drafting)</span></div></div>
<dl class="card"><dt>Machine</dt><dd>{E(r["machine"] or "–")}</dd><dt>Window</dt><dd>{when(r["window_since"])} to {when(r["window_until"])}</dd>
<dt>Unreachable</dt><dd>{E(", ".join(f"{k}: {v}" for k, v in fails.items())) or "none"}</dd></dl>
<div class="grid2"><section class="card"><h2>Redactions by type</h2><table><tbody>{red_rows or "<tr><td class=muted>None recorded.</td></tr>"}</tbody></table></section>
<section class="card"><h2>Signals detected</h2><p class="small muted">Counts by account and type.</p><table><thead><tr><th>Account</th><th>Type</th><th class="num">Signals</th><th class="num">Occurrences</th></tr></thead>
<tbody>{sig_rows or "<tr><td class=muted colspan=4>No signals stored for this run.</td></tr>"}</tbody></table></section></div>"""
    return page(ctx, "Run", body, "runs")


def log_page(ctx: Ctx, q: dict) -> bytes:
    account, kind, text = q.get("account", ""), q.get("kind", ""), q.get("q", "")
    period, grain = q.get("period", ""), q.get("grain", "day")
    sql, args = "SELECT * FROM events WHERE 1=1", []
    if account:
        sql += " AND account = ?"
        args.append(account)
    if kind:
        sql += " AND kind LIKE ?"
        args.append(kind + "%")
    if text:
        sql += " AND summary LIKE ?"
        args.append(f"%{text}%")
    evs = ctx.con.execute(sql + " ORDER BY at DESC LIMIT 2000", args).fetchall()
    if period:
        evs = [e for e in evs if e["at"] and edb.bucket_key(e["at"][:10], grain if grain in GRAINS else "day") == period]
    kinds = sorted({r[0].split(".")[0] for r in ctx.con.execute("SELECT DISTINCT kind FROM events")})
    opts = "".join(f'<option value="{k}"{" selected" if k == kind else ""}>{k}</option>' for k in kinds)
    aopts = "".join(f'<option value="{a}"{" selected" if a == account else ""}>{a}</option>' for a in ctx.accounts)
    sess = ""
    if period:
        rows = [
            r
            for r in ctx.con.execute("SELECT account, day, active_s FROM sessions WHERE day != ''")
            if edb.bucket_key(r["day"], grain) == period
        ]
        if account:
            rows = [r for r in rows if r["account"] == account]
        by: dict[str, list] = {}
        for r in rows:
            by.setdefault(r["account"], []).append(r)
        sess = (
            "<section class='card'><h2>Sessions in this period</h2><table><thead><tr><th>Account</th><th class=num>Sessions</th><th class=num>Active hours</th></tr></thead><tbody>"
            + "".join(
                f'<tr><td><a href="{ctx.url("a/" + a)}">{E(a)}</a></td><td class="num">{len(v)}</td><td class="num">{sum(x["active_s"] or 0 for x in v) / 3600:.1f}</td></tr>'
                for a, v in sorted(by.items())
            )
            + "</tbody></table></section>"
        )
    body = f"""<div><h1>Log{f" · {E(short_period(period))}" if period else ""}</h1><p class="muted">Every run, stage, decision, apply, revert and warning evolve has recorded{f", for {E(account)}" if account else ""}.
{len(evs)} entries{" (newest 2,000)" if len(evs) >= 2000 else ""}.</p></div>{sess}
<form class="row card" method="get" action="{ctx.url("log")}"><select name="kind"><option value="">Everything</option>{opts}</select>
<select name="account"><option value="">All accounts</option>{aopts}</select><input name="q" value="{E(text)}" placeholder="Search" style="flex:1;min-width:160px">
{f'<input type="hidden" name="period" value="{E(period)}"><input type="hidden" name="grain" value="{E(grain)}">' if period else ""}<button>Filter</button>
{f'<a class="pill" href="{ctx.url("log")}">Clear</a>' if (account or kind or text or period) else ""}</form>
<section class="card">{event_list(ctx, evs, walls=not account)}</section>"""
    return page(ctx, "Log", body, "log")


# ---------------------------------------------------------------- server


def make_handler(home: Path, cfg: dict, dbfile: Path, token: str, dry_run: bool):
    base = f"/{token}/"

    class Handler(BaseHTTPRequestHandler):
        server_version = "evolve"
        sys_version = ""

        def log_message(self, fmt, *a):
            sys.stderr.write(f"{self.command} {self.path.replace(token, '…')} {a[1] if len(a) > 1 else ''}\n")

        def _host_ok(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _route(self) -> tuple[str, dict] | None:
            if not self._host_ok() or not self.path.startswith(base):
                return None
            path, _, qs = self.path[len(base) :].partition("?")
            return path.strip("/"), {k: v[0] for k, v in parse_qs(qs).items()}

        def _ctx(self) -> tuple[Ctx, sqlite3.Connection]:
            con = edb.connect(dbfile)
            return Ctx(home, cfg, con, base, dry_run), con

        def do_GET(self):  # noqa: N802
            r = self._route()
            if r is None:
                return self._send(404, b"not found", "text/plain")
            path, q = r
            ctx, con = self._ctx()
            try:
                parts = path.split("/") if path else []
                body = None
                if not parts:
                    body = overview(ctx, q)
                elif parts == ["runs"]:
                    body = runs_page(ctx)
                elif len(parts) == 2 and parts[0] == "runs":
                    body = run_page(ctx, parts[1])
                elif parts == ["log"]:
                    body = log_page(ctx, q)
                elif len(parts) == 2 and parts[0] == "a" and parts[1] in ctx.item_accounts:
                    body = account_page(ctx, parts[1], q)
                elif len(parts) == 4 and parts[0] == "a" and parts[2] == "item":
                    body = item_page(ctx, parts[1], parts[3], q)
                if body is None:
                    return self._send(404, b"not found", "text/plain")
                self._send(200, body)
            finally:
                con.close()

        def do_POST(self):  # noqa: N802
            r = self._route()
            if r is None or r[0] != "decide":
                return self._send(404, b"not found", "text/plain")
            port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return self._json(403, {"error": "bad origin"})
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json(415, {"error": "send JSON"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n))
                row = dec.record(
                    home,
                    str(body["item_id"]),
                    str(body["decision"]),
                    str(body.get("note") or ""),
                    source="dashboard",
                    account=str(body["account"]),
                    dry_run=dry_run,
                )
            except (ValueError, KeyError, TypeError) as e:
                return self._json(400, {"error": str(e)})
            except LookupError as e:
                return self._json(404, {"error": str(e)})
            except PermissionError as e:
                return self._json(403, {"error": str(e)})
            if not dry_run:
                edb.sync(home, cfg, path=dbfile)  # decisions.jsonl is the record; the database follows it
            self._json(200, {"ok": True, "decision": row["decision"], "item_id": row["item_id"], "dry_run": dry_run})

    return Handler


def make_server(home: Path, cfg: dict, dbfile: Path, port: int = 0, dry_run: bool = False) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(16)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(home, cfg, dbfile, token, dry_run))
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/{token}/"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=None, help="default: dashboard.port in config, else a random free port")
    ap.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    ap.add_argument(
        "--dry-run", action="store_true", help="decisions are checked but not written; the database is synced in memory only"
    )
    ap.add_argument("--no-sync", action="store_true", help="serve the database as it is")
    a = ap.parse_args(argv)
    home = evolve_home()
    cfg = load_config() if (home / "config.yaml").exists() else {}
    dbfile = edb.db_path(home, cfg)
    if a.dry_run:
        import tempfile

        dbfile = Path(tempfile.mkdtemp(prefix="evolve-dash-")) / "evolve.db"  # a throwaway copy; ~/.evolve is not touched
        edb.sync(home, cfg, path=dbfile)
    elif not a.no_sync:
        c = edb.sync(home, cfg, path=dbfile)
        print(f"synced {dbfile}: " + ", ".join(f"{k} {v}" for k, v in c.items()), file=sys.stderr)
    port = a.port if a.port is not None else int(((cfg.get("dashboard") or {}).get("port")) or 0)
    srv, url = make_server(home, cfg, dbfile, port, a.dry_run)
    if not a.dry_run:
        con = edb.connect(dbfile)
        edb.log_event(con, "dashboard.opened", f"Dashboard opened on port {srv.server_address[1]}")
        con.close()
    print(url, flush=True)
    if a.open:
        subprocess.run(["open", url], check=False)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
