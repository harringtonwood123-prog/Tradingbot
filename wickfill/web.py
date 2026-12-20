"""Local web dashboard: python -m wickfill web  ->  http://127.0.0.1:8765

Runs only on your own computer (bound to 127.0.0.1). Read-only plus the same
`check` you run in the terminal. There is no order button: trading stays in the
terminal `trade` command with its typed confirmation.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import secrets
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from .config import Config
from .models import UTC, Bar
from .sessions import ET, in_window

E = html.escape

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--muted:#5d6670;--line:#dde1e6;--buy:#137a3a;--buy-bg:#e5f5ea;
--wait:#8a5a00;--wait-bg:#fdf1d8;--avoid:#a3242a;--avoid-bg:#fbe7e8;--accent:#2457c5;--up:#1f9d55;--down:#d64545;
--trig:#c98a00;--tgt:#1f9d55;--stop:#d64545;--grid:#e9ecef}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#111418;--card:#1a1f25;--ink:#e6e9ed;--muted:#9aa4ae;
--line:#2c333b;--buy:#5fd38b;--buy-bg:#16301f;--wait:#f2c35b;--wait-bg:#33290f;--avoid:#ff8a8f;--avoid-bg:#3a1719;
--accent:#7aa5ff;--grid:#232a31}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
header{background:var(--card);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header b{font-size:17px}nav a{color:var(--muted);text-decoration:none;margin-right:14px;font-weight:500}nav a.on{color:var(--accent)}
main{max-width:1100px;margin:0 auto;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:14px}
.note{color:var(--muted);font-size:13px}
form .row{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;margin-bottom:10px}
label{display:flex;flex-direction:column;font-size:12px;color:var(--muted);gap:4px}
input,select{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:7px;background:var(--bg);color:var(--ink);min-width:0}
input.t{width:260px;max-width:100%}input.n{width:96px}
button{font:inherit;font-weight:600;padding:8px 16px;border:0;border-radius:7px;background:var(--accent);color:#fff;cursor:pointer}
.v{display:inline-block;font-weight:700;padding:3px 10px;border-radius:6px;margin-right:8px}
.BUY{background:var(--buy-bg);color:var(--buy)}.WAIT{background:var(--wait-bg);color:var(--wait)}.AVOID{background:var(--avoid-bg);color:var(--avoid)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin:12px 0}
.k{border:1px solid var(--line);border-radius:8px;padding:8px;overflow-wrap:anywhere}.k span{display:block;font-size:12px;color:var(--muted)}.k b{font-size:16px}
ul{margin:6px 0 0 18px;padding:0}li{margin:2px 0}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-weight:600}.scroll{overflow-x:auto}
pre{white-space:pre-wrap;font-size:13px;margin:0}
svg{width:100%;height:auto;display:block}
.err{color:var(--avoid)}
tr.chg td{background:var(--wait-bg)}.sm{padding:3px 8px;font-size:12px;font-weight:600;border-radius:5px}
.ghost{background:transparent;color:var(--muted);border:1px solid var(--line)}.ok{background:var(--buy-bg);color:var(--buy)}
td form{display:inline;margin:0}details{margin-bottom:10px}summary{cursor:pointer;color:var(--accent);font-weight:600;padding:4px 0}
"""


def _page(title: str, active: str, body: str, script: str = "", nonce: str = "") -> bytes:
    tabs = [("/", "Check"), ("/live", "Live"), ("/ledger", "Ledger"), ("/report", "Report"), ("/worker", "Paper worker")]
    nav = "".join(f'<a href="{h}" class="{"on" if h == active else ""}">{n}</a>' for h, n in tabs)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{E(title)}</title><style>{CSS}</style></head>
<body><header><b>Wick Fill</b><nav>{nav}</nav></header><main>{body}
<p class="note">Educational tool only. Not financial advice. Nothing here predicts or promises profit.
No orders are sent from this page.</p></main>{f'<script nonce="{nonce}">{script}</script>' if script else ''}</body></html>""".encode()


def parse_amount(text: str) -> float | None:
    """'5.2M' -> 5200000, '850K' -> 850000, '32%' -> 32. None if unreadable."""
    t = text.strip().upper().replace(",", "").rstrip("%")
    mult = {"K": 1e3, "M": 1e6, "B": 1e9}.get(t[-1:], 1.0)
    try:
        return float(t[:-1] if mult != 1.0 else t) * mult
    except ValueError:
        return None


def chart_svg(bars: list[Bar], tz: ZoneInfo, trigger: float | None, target: float | None, stop: float | None,
              wick: Bar | None, reclaim: Bar | None) -> str:
    if not bars:
        return '<p class="note">No closed 15-minute bars in this session yet.</p>'
    w, h, pl, pr, pt, pb = 760, 260, 54, 70, 12, 26
    levels = [x for x in (trigger, target, stop) if x]
    lo = min([b.low for b in bars] + levels)
    hi = max([b.high for b in bars] + levels)
    pad = (hi - lo) * 0.06 or hi * 0.01 or 1
    lo, hi = lo - pad, hi + pad

    def y(v: float) -> float:
        return pt + (hi - v) / (hi - lo) * (h - pt - pb)

    step = (w - pl - pr) / len(bars)
    bw = max(2.0, step * 0.6)
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="15-minute candles">']
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        out.append(f'<line x1="{pl}" x2="{w - pr}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="var(--grid)"/>'
                   f'<text x="{pl - 6}" y="{y(v) + 4:.1f}" font-size="11" text-anchor="end" fill="var(--muted)">{v:.4g}</text>')
    for i, b in enumerate(bars):
        cx = pl + step * (i + 0.5)
        col = "var(--up)" if b.close >= b.open else "var(--down)"
        top, bot = y(max(b.open, b.close)), y(min(b.open, b.close))
        ring = ""
        if wick is not None and b.ts == wick.ts:
            ring = ' stroke="var(--trig)" stroke-width="2"'
        elif reclaim is not None and b.ts == reclaim.ts:
            ring = ' stroke="var(--accent)" stroke-width="2"'
        out.append(f'<line x1="{cx:.1f}" x2="{cx:.1f}" y1="{y(b.high):.1f}" y2="{y(b.low):.1f}" stroke="{col}"/>'
                   f'<rect x="{cx - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{max(1.0, bot - top):.1f}" '
                   f'fill="{col}"{ring}><title>{b.ts.astimezone(tz):%H:%M} O {b.open} H {b.high} L {b.low} C {b.close}</title></rect>')
        if i % max(1, len(bars) // 6) == 0:
            out.append(f'<text x="{cx:.1f}" y="{h - 8}" font-size="11" text-anchor="middle" fill="var(--muted)">'
                       f'{b.ts.astimezone(tz):%H:%M}</text>')
    for v, name, col in ((target, "target", "var(--tgt)"), (trigger, "trigger", "var(--trig)"), (stop, "stop", "var(--stop)")):
        if v:
            out.append(f'<line x1="{pl}" x2="{w - pr}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="{col}" stroke-dasharray="5 4"/>'
                       f'<text x="{w - pr + 6}" y="{y(v) + 4:.1f}" font-size="11" fill="{col}">{name} {v:.4g}</text>')
    out.append("</svg>")
    return "".join(out)


def _fmt(v: Any, pct: bool = False) -> str:
    if v is None:
        return "-"
    return f"{v * 100:.0f}%" if pct else (f"{v:.4g}" if isinstance(v, float) else E(str(v)))


def render_result(ev: Any, ctx: Any, tz: ZoneInfo, cfg: Config, label: str, ledger_notes: list[str]) -> str:
    from .trading import buy_zone, verdict

    v, why = verdict(ev, cfg.check)
    bars: list[Bar] = []
    if ctx.day is not None:
        s, e = ctx.day.session_window(ev.session)
        bars = in_window(ctx.bars, s, e)
    zone = buy_zone(ev, cfg.check)
    b = ev.arms.get("baseline")
    tiles = [("State", E(ev.state.replace("_", " ").title())), ("Trigger", _fmt(ev.trigger)), ("Target", _fmt(ev.target)), ("Stop", _fmt(ev.stop)),
             ("R:R at close", _fmt(ev.chart_rr)), ("Progress", _fmt(ev.chart_progress, True)),
             ("Change vs prior close", _fmt(ev.verified_change, True)),
             ("Buy zone", f"{zone[0]:.4g}-{zone[1]:.4g}" if zone else "-")]
    if b is not None and b.entered:
        tiles.append(("Paper size", f"{b.shares} sh ({E(b.binding_cap)})"))
    q = ev.quote
    quote_txt = (f"{E(q.source)} {E(q.venue or '')}: bid {q.bid:g} x {q.bid_size:g}, ask {q.ask:g} x {q.ask_size:g}, "
                 f"at {q.ts.astimezone(tz):%H:%M:%S}" if q and q.ts else ("quote incomplete" if q else "no quote"))
    reasons = list(ev.reasons)
    for arm, d in ev.arms.items():
        if d.reasons != ev.reasons or d.state != ev.state:
            reasons += [f"{arm}: {d.state}" + (f" - {'; '.join(d.reasons)}" if d.reasons else "")]
    items = "".join(f"<li>{E(r)}</li>" for r in reasons + ctx.notes + ledger_notes)
    return f"""<div class="card"><div><span class="v {v}">{v}</span><b>{E(ev.symbol)}</b>
<span class="note"> {E(ev.session)} session, as of {ev.as_of.astimezone(tz):%a %b %d %H:%M %Z}</span></div>
<p>{E(why)}</p><div class="grid">{''.join(f'<div class="k"><span>{a}</span><b>{c}</b></div>' for a, c in tiles)}</div>
{chart_svg(bars, tz, ev.trigger, ev.target, ev.stop, ev.wick, ev.reclaim)}
<p class="note">Halt: {E(ev.flags.halt)} | Filings: {E(ev.flags.filings)} {E(ev.flags.filings_detail)} |
Catalyst: {E(ev.flags.catalyst)} | Quote: {quote_txt}<br>Data: {E(label)}. Orange outline = wick candle,
blue outline = reclaim candle.</p>{f'<ul>{items}</ul>' if items else ''}</div>"""


class App:
    def __init__(self, cfg: Config, alpaca_factory: Any = None) -> None:
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.display.local_tz)
        self.token = secrets.token_urlsafe(16)
        self._alpaca_factory = alpaca_factory
        self.last: str = ""
        from .live import LiveWatch
        self.live = LiveWatch(cfg, lambda c: self.alpaca())

    def alpaca(self) -> Any:
        if self._alpaca_factory is not None:
            return self._alpaca_factory(self.cfg)
        from .cli_check import _alpaca
        return _alpaca(self.cfg)

    # ---- pages -----------------------------------------------------------

    def check_page(self) -> bytes:
        sel = lambda name, opts, d: (f'<select name="{name}">' + "".join(  # noqa: E731
            f'<option{" selected" if o == d else ""}>{o}</option>' for o in opts) + "</select>")
        form = f"""<div class="card"><form method="post" action="/check"><input type="hidden" name="token" value="{self.token}">
<div class="row"><label>Tickers (from your scanner)<input class="t" name="tickers" placeholder="XHG ABCD" required autofocus></label>
<label>Session{sel('session', ['auto', 'premarket', 'regular', 'afterhours'], 'auto')}</label>
<label>Halt status{sel('halt', ['unknown', 'trading', 'halted'], 'unknown')}</label>
<label>Filings{sel('filings', ['auto', 'clear', 'dilution', 'reverse_split', 'unknown'], 'auto')}</label></div>
<div class="row"><label>Bid<input class="n" name="bid" inputmode="decimal"></label><label>Ask<input class="n" name="ask" inputmode="decimal"></label>
<label>Bid size (shares)<input class="n" name="bid_size" inputmode="numeric"></label><label>Ask size (shares)<input class="n" name="ask_size" inputmode="numeric"></label>
<label>Quote time<input class="n" name="quote_time" placeholder="now"></label><label>Venue<input class="n" name="venue" value="Webull"></label></div>
<div class="row"><label>Check as of (blank = now; past = replay)<input class="n" name="as_of" placeholder="2026-12-18T10:30" style="width:170px"></label>
<label style="flex-direction:row;align-items:center;gap:6px"><input type="checkbox" name="save" checked> Save to ledger</label>
<button>Check</button></div>
<p class="note">Quote fields are for one ticker: copy bid, ask and sizes from Webull. Leave them blank to see the chart
and levels only. Without a quote, a confirmed halt status and clean filings the verdict can't be BUY.</p></form></div>"""
        return _page("Wick Fill - Check", "/", form + self.last)

    def run_check(self, f: dict[str, str]) -> bytes:
        from .checkrun import auto_flags, run_check
        from .cli import _clean_tickers
        from .cli_check import _calendar, manual_quote, parse_when
        from .ledger import Ledger
        from .providers.edgar import Edgar
        from .setup15 import Flags

        cfg, tz = self.cfg, self.tz
        out: list[str] = []
        tickers = _clean_tickers(f.get("tickers", "").replace(",", " ").split())
        try:
            alpaca = self.alpaca()
        except Exception as exc:
            self.last = f'<div class="card err">{E(str(exc))}</div>'
            return self.check_page()
        now = datetime.now(UTC)
        try:
            as_of = parse_when(f.get("as_of") or None, tz, now.astimezone(tz).date()) or now
        except ValueError:
            self.last = '<div class="card err">Could not read the "as of" time. Use 2026-12-18T10:30.</div>'
            return self.check_page()
        mode = "prospective" if abs((now - as_of).total_seconds()) < 300 else "replay"
        quote_given = any(f.get(k) for k in ("bid", "ask", "bid_size", "ask_size"))
        if quote_given and len(tickers) != 1:
            self.last = '<div class="card err">Quote fields apply to one ticker at a time.</div>'
            return self.check_page()
        calendar, cal_label = _calendar(alpaca, as_of)
        edgar = None
        try:
            edgar = Edgar(os.environ.get("SEC_USER_AGENT", ""))
        except ValueError:
            pass
        delay = cfg.data.check_bars_delay_minutes
        label = f"Alpaca 15m bars, {alpaca.feed.upper()} feed" + (f", {delay} min delayed" if delay else "") + f"; {cal_label}"
        ledger = Ledger(cfg.ledger_path) if f.get("save") else None
        if mode == "replay":
            out.append('<div class="card note">Replay: the as-of time is in the past. Rows are labelled replay and kept out of results.</div>')
        for sym in tickers:
            quote = None
            if quote_given:
                ns = argparse.Namespace(quote=" ".join(f.get(k, "") or "x" for k in ("bid", "ask", "bid_size", "ask_size")),
                                        quote_time=(f.get("quote_time") if f.get("quote_time", "now") not in ("", "now")
                                                    else now.isoformat()), venue=f.get("venue", ""))
                try:
                    quote = manual_quote(ns, tz, as_of.astimezone(tz).date())
                except ValueError:
                    quote = None
            halt = f.get("halt", "unknown")
            notes: list[str] = []
            if f.get("filings", "auto") == "auto":
                flags, notes = auto_flags(sym, edgar, alpaca, as_of.date(), cfg.check, halt)
            else:
                flags = Flags(halt=halt, filings=f["filings"])
            session = None if f.get("session", "auto") == "auto" else f["session"]
            try:
                ev, ctx = run_check(sym, as_of, alpaca, calendar, quote, flags, cfg.check, session, delay)
            except Exception as exc:
                out.append(f'<div class="card err">{E(sym)}: data request failed ({E(type(exc).__name__)}: {E(str(exc)[:200])})</div>')
                continue
            ctx.notes += notes
            lnotes: list[str] = []
            if ledger is not None and ctx.day is not None and ctx.cutoff is not None:
                _, _, lnotes = ledger.record_check(ev, now, mode, "web: " + (f.get("venue") or "manual"), label,
                                                   ctx.day.day.isoformat(), ctx.cutoff)
            out.append(render_result(ev, ctx, tz, cfg, label, ["ledger: " + n for n in lnotes]))
        if ledger is not None:
            ledger.close()
        self.last = "".join(out) or '<div class="card note">No valid tickers.</div>'
        return self.check_page()

    # ---- live watchlist --------------------------------------------------------

    def live_html(self) -> tuple[str, str]:
        lw, tz = self.live, self.tz
        lw.refresh()
        tok = f'<input type="hidden" name="token" value="{self.token}">'
        if not lw.rows:
            return '<div class="card note">Your watchlist is empty. Add tickers from your scanner above.</div>', "Live - Wick Fill"
        now = lw.clock()
        from .paper_feed import load_candidates
        enrolled = {c.get("symbol") for c in load_candidates()
                    if str(c.get("entered_at", ""))[:10] and
                    datetime.fromisoformat(c["entered_at"]).astimezone(ET).date() == now.astimezone(ET).date()}
        body = []
        for r in lw.rows.values():
            ev = r.ev
            q = ev.quote if ev is not None else None
            age = f" ({(now - q.ts).total_seconds():.0f}s old)" if q and q.ts else ""
            quote = (f"{q.bid:g} x {q.bid_size:g} / {q.ask:g} x {q.ask_size:g}{age}"
                     if q and None not in (q.bid, q.ask, q.bid_size, q.ask_size) else "-")
            last = (f"{ev.last_bar.close:g} @ {(ev.last_bar.ts + timedelta(minutes=15)).astimezone(tz):%H:%M}"
                    if ev is not None and ev.last_bar else "-")
            b = ev.arms.get("baseline") if ev is not None else None
            nxt = "unknown" if r.halt == "trading" else "trading"
            halt_btn = (f'<form method="post" action="/live/halt">{tok}<input type="hidden" name="symbol" value="{E(r.symbol)}">'
                        f'<input type="hidden" name="value" value="{nxt}"><button class="sm {"ok" if r.halt == "trading" else "ghost"}" '
                        f'title="Confirm in Webull that it is not halted">{"trading &#10003;" if r.halt == "trading" else "mark trading"}</button></form>')
            rm = (f'<form method="post" action="/live/remove">{tok}<input type="hidden" name="symbol" value="{E(r.symbol)}">'
                  f'<button class="sm ghost" title="Remove">&times;</button></form>')
            changed = r.changed_at is not None and (now - r.changed_at) < timedelta(minutes=5)
            verdict = f'<span class="v {r.verdict}">{r.verdict}</span>' if r.verdict else ("error" if r.error else "...")
            badge = ' <span class="note" title="Enrolled in the paper worker">paper</span>' if r.symbol in enrolled else ""
            body.append(f'<tr class="{"chg" if changed else ""}"><td><b>{E(r.symbol)}</b>{badge}</td><td>{verdict}</td>'
                        f'<td>{E((r.state or "").replace("_", " ").title()) or E(r.error)}</td><td>{last}</td><td>{quote}</td>'
                        f'<td>{_fmt(ev.trigger if ev else None)}</td><td>{_fmt(ev.target if ev else None)}</td>'
                        f'<td>{_fmt(ev.stop if ev else None)}</td><td>{_fmt(b.rr if b else None)}</td><td>{halt_btn}</td>'
                        f'<td>{r.changed_at.astimezone(tz).strftime("%H:%M:%S") if r.changed_at else "-"}</td><td>{rm}</td></tr>')
        cols = ["Ticker", "Verdict", "State", "Last 15m close", "Bid x size / Ask x size", "Trigger", "Target", "Stop",
                "R:R at ask", "Halt", "Changed", ""]
        table = (f'<div class="card"><div class="scroll"><table><tr>{"".join(f"<th>{c}</th>" for c in cols)}</tr>'
                 f'{"".join(body)}</table></div><p class="note">Highlighted rows changed state in the last 5 minutes. '
                 'R:R at ask uses the live quote. "Halt" is your own confirmation from Webull and resets each day.</p></div>')
        cards = []
        for r in lw.rows.values():
            if r.ev is None:
                continue
            extra = ["live: " + n for n in r.exit_notes]
            cards.append(f'<details id="d-{E(r.symbol)}"><summary>{E(r.symbol)}: chart and details</summary>'
                         f'{render_result(r.ev, r.ctx, tz, self.cfg, r.label, extra)}</details>')
        err = f'<div class="card err">{E(lw.error)}</div>' if lw.error else ""
        buys = [r.symbol for r in lw.rows.values() if r.verdict == "BUY"]
        title = f"BUY {' '.join(buys)} - Wick Fill" if buys else f"Live ({len(lw.rows)}) - Wick Fill"
        return err + table + "".join(cards), title

    def live_page(self, nonce: str) -> bytes:
        tok = f'<input type="hidden" name="token" value="{self.token}">'
        opts = "".join(f"<option>{E(s)}</option>" for s in self.live.rows)
        forms = f"""<div class="card"><form method="post" action="/live/add">{tok}<div class="row">
<label>Add tickers to watch<input class="t" name="tickers" placeholder="XHG ABCD" required></label>
<label>Webull price<input class="n" name="price" inputmode="decimal"></label>
<label>Webull % change<input class="n" name="change" inputmode="decimal" placeholder="32"></label>
<label>Webull volume<input class="n" name="volume" placeholder="5.2M"></label><button>Add</button>
<span class="note" id="upd">loading...</span></div>
<p class="note">To enroll one ticker in the paper worker, also fill in the price, % change and volume your Webull
scanner shows, during regular hours. Without those numbers the ticker is only watched here.</p></form>
<form method="post" action="/live/quote">{tok}<div class="row"><label>Paste a Webull quote for<select name="symbol">{opts}</select></label>
<label>Bid<input class="n" name="bid" inputmode="decimal"></label><label>Ask<input class="n" name="ask" inputmode="decimal"></label>
<label>Bid size (shares)<input class="n" name="bid_size" inputmode="numeric"></label><label>Ask size (shares)<input class="n" name="ask_size" inputmode="numeric"></label>
<button>Use quote</button></div><p class="note">Quotes refresh every {self.live.quote_seconds}s from Alpaca's {E(self.cfg.data.feed.upper())} feed
(one exchange only). A pasted Webull quote is used instead for {self.cfg.check.quote_max_age_seconds}s.
Candles refresh when a new 15-minute bar closes. This page only updates while it is open.</p></form></div>"""
        try:
            html_, title = self.live_html()
        except Exception as exc:
            html_, title = f'<div class="card err">{E(str(exc))}</div>', "Live - Wick Fill"
        script = ("const upd=()=>document.getElementById('upd');"
                  "async function tick(){try{const r=await fetch('/api/live',{cache:'no-store'});const j=await r.json();"
                  "const open=[...document.querySelectorAll('details[open]')].map(d=>d.id);"
                  "document.getElementById('live').innerHTML=j.html;"
                  "open.forEach(id=>{const d=document.getElementById(id);if(d)d.open=true});"
                  "document.title=j.title;upd().textContent='updated '+j.updated;}"
                  "catch(e){upd().textContent='connection lost: is the terminal window still running?';}}"
                  f"tick();setInterval(tick,{self.live.quote_seconds * 1000});")
        return _page(title, "/live", forms + f'<div id="live">{html_}</div>', script, nonce)

    def live_json(self) -> bytes:
        try:
            html_, title = self.live_html()
        except Exception as exc:
            html_, title = f'<div class="card err">{E(str(exc))}</div>', "Live - Wick Fill"
        return json.dumps({"html": html_, "title": title,
                           "updated": self.live.clock().astimezone(self.tz).strftime("%H:%M:%S")}).encode()

    def live_post(self, path: str, f: dict[str, str]) -> None:
        from .cli import _clean_tickers
        from .setup15 import Quote

        lw = self.live
        sym = f.get("symbol", "").upper()
        if path == "/live/add":
            syms = _clean_tickers(f.get("tickers", "").replace(",", " ").split())
            lw.add(syms)
            nums = [parse_amount(f.get(k, "")) for k in ("price", "change", "volume")]
            if len(syms) == 1 and all(n is not None and n > 0 for n in nums):
                from .paper_feed import enroll
                from .sessions import session_of
                now = lw.clock()
                cal, _ = lw.calendar(now)
                td = cal.get(now.astimezone(ET).date())
                enroll(syms[0], nums[0], nums[1], nums[2], now, session_of(now, td) if td else None)  # type: ignore[arg-type]
        elif path == "/live/remove":
            lw.remove(sym)
        elif path == "/live/halt":
            lw.set_halt(sym, f.get("value", "unknown"))
        elif path == "/live/quote":
            def num(k: str) -> float | None:
                try:
                    return float(f.get(k, ""))
                except ValueError:
                    return None
            lw.set_quote(sym, Quote(num("bid"), num("ask"), num("bid_size"), num("ask_size"), lw.clock(),
                                    "Webull (pasted)", "manual"))

    def ledger_page(self) -> bytes:
        from .ledger import Ledger

        if not Path(self.cfg.ledger_path).exists():
            return _page("Ledger", "/ledger", '<div class="card note">No ledger yet. Run a check first.</div>')
        led = Ledger(self.cfg.ledger_path)
        obs = led.rows("SELECT observed_at, symbol, session, state, mode, trigger, stop, target, chart_rr, ask "
                       "FROM observations ORDER BY id DESC LIMIT 100")
        pos = led.rows("SELECT * FROM positions ORDER BY id DESC LIMIT 100")
        led.close()

        def table(cols: list[str], rows: list[Any], fmt: Any) -> str:
            head = "".join(f"<th>{c}</th>" for c in cols)
            body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in fmt(r)) + "</tr>" for r in rows)
            return f'<div class="scroll"><table><tr>{head}</tr>{body}</table></div>'

        def when(s: str) -> str:
            return datetime.fromisoformat(s).astimezone(self.tz).strftime("%b %d %H:%M") if s else "-"

        t1 = table(["Time", "Ticker", "Session", "State", "Mode", "Trigger", "Stop", "Target", "R:R", "Ask"], obs,
                   lambda r: [when(r["observed_at"]), E(r["symbol"]), E(r["session"]), E(r["state"]), E(r["mode"]),
                              _fmt(r["trigger"]), _fmt(r["stop"]), _fmt(r["target"]), _fmt(r["chart_rr"]), _fmt(r["ask"])])
        t2 = table(["#", "Ticker", "Arm", "Status", "Shares left", "Entry", "Stop", "Target", "Mode", "Note"], pos,
                   lambda r: [r["id"], E(r["symbol"]), E(r["arm"]), E(r["status"]), f"{r['remaining']}/{r['shares']}",
                              _fmt(r["entry"]), _fmt(r["stop"]), _fmt(r["target"]), E(r["mode"]), E(r["unsupported_reason"] or "")])
        body = (f'<div class="card"><h3>Recent checks</h3>{t1}</div>'
                f'<div class="card"><h3>Modeled paper positions</h3><p class="note">Ledger rows only. Never sent to a broker. '
                f'Grade them with <code>python -m wickfill exit-check</code>.</p>{t2}</div>')
        return _page("Ledger", "/ledger", body)

    def report_page(self) -> bytes:
        from .ledger import Ledger
        from .report import format_report

        if not Path(self.cfg.ledger_path).exists():
            return _page("Report", "/report", '<div class="card note">No ledger yet.</div>')
        led = Ledger(self.cfg.ledger_path)
        text = format_report(led, self.cfg.fees)
        led.close()
        return _page("Report", "/report", f'<div class="card"><pre>{E(text)}</pre></div>')

    def worker_page(self) -> bytes:
        rows: list[dict[str, Any]] = []
        for d in ("shadow", "fixture"):
            p = Path("data/paper-worker") / d / "comparison.jsonl"
            if p.exists():
                for line in p.read_text().splitlines()[-200:]:
                    try:
                        rows.append({"lane": d, **json.loads(line)})
                    except ValueError:
                        pass
        if not rows:
            return _page("Paper worker", "/worker", '<div class="card note">No paper-worker output yet in data/paper-worker.</div>')
        cols = ["lane", "kind", "symbol", "session", "state", "baseline", "two_r", "partial", "size", "ask", "signal_rr", "observed_at"]
        body = "".join("<tr>" + "".join(f"<td>{E(str(r.get(c, '') if r.get(c) is not None else '-'))}</td>" for c in cols)
                       + "</tr>" for r in reversed(rows))
        return _page("Paper worker", "/worker", f'<div class="card"><h3>Paper worker log</h3><div class="scroll"><table><tr>'
                     + "".join(f"<th>{c}</th>" for c in cols) + f"</tr>{body}</table></div></div>")


def make_handler(app: App, port: int) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: bytes, code: int = 200, nonce: str = "", ctype: str = "text/html; charset=utf-8",
                  location: str = "") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            script = f"; script-src 'nonce-{nonce}'; connect-src 'self'" if nonce else ""
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'{script}")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in allowed_hosts

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                return self._send(b"Forbidden", 403)
            path = urlparse(self.path).path
            if path == "/live":
                nonce = secrets.token_urlsafe(12)
                return self._send(app.live_page(nonce), nonce=nonce)
            if path == "/api/live":
                return self._send(app.live_json(), ctype="application/json")
            pages = {"/": app.check_page, "/ledger": app.ledger_page, "/report": app.report_page, "/worker": app.worker_page}
            if path not in pages:
                return self._send(b"Not found", 404)
            self._send(pages[path]())

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if not self._host_ok() or path not in ("/check", "/live/add", "/live/remove", "/live/halt", "/live/quote"):
                return self._send(b"Forbidden", 403)
            length = min(int(self.headers.get("Content-Length") or 0), 20_000)
            form = {k: v[0].strip() for k, v in parse_qs(self.rfile.read(length).decode("utf-8", "replace")).items()}
            if not secrets.compare_digest(form.get("token", ""), app.token):
                return self._send(b"Forbidden: stale form, reload the page", 403)
            if path == "/check":
                return self._send(app.run_check(form))
            app.live_post(path, form)
            self._send(b"", 303, location="/live")

        def log_message(self, fmt: str, *args: Any) -> None:  # keep the terminal quiet
            pass

    return Handler


def serve(cfg: Config, port: int = 8765, open_browser: bool = True) -> None:
    from .cli import load_env

    load_env()
    app = App(cfg)
    server = HTTPServer(("127.0.0.1", port), make_handler(app, port))
    url = f"http://127.0.0.1:{port}/"
    print(f"Wick Fill dashboard running at {url}  (only this computer can open it; press Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
