"""Quote-checked backtest of the 15-minute wick-fill rules over a list of ticker-days.

    python -m wickfill backtest --list examples/backtest_candidates.csv

For each ticker-day it replays the regular session one closed 15m candle at a time,
using only data that existed at that moment (Alpaca SIP history, available on the
free plan once it is 15+ minutes old). When the chart qualifies, it looks up the real
consolidated quote at that moment and applies the same ask, R:R, progress and size
gates as live checks. Exits use 1-minute bars to find when a level was touched and
then the real quotes in that minute: a target counts only if a bid at or above it
showed enough size, a stop fills at the first bid at or below it with enough size.
Anything without quote support is reported as unsupported, never as a win or loss.

Not modeled: halts (historical halt status is not checked), queue position, partial
fills, fees (unless you verify them), and the bias in how the ticker list was chosen.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .exits import watch_outcome
from .models import UTC, Bar
from .sessions import BAR, Calendar, in_window, prior_regular_close
from .setup15 import ARMS, CheckConfig, Flags, Quote, evaluate

SIP_SHARES_FROM = date(2025, 11, 3)  # Alpaca: CTA/UTP quote sizes are shares from this date
MINUTE = timedelta(minutes=1)


@dataclass
class Leg:
    kind: str
    shares: int
    price: float | None
    ts: datetime | None
    supported: bool
    note: str = ""


@dataclass
class Trade:
    symbol: str
    day: date
    arm: str
    entry_ts: datetime
    entry: float
    shares: int
    stop: float
    target: float
    cap: str
    legs: list[Leg] = field(default_factory=list)
    status: str = "OPEN"  # CLOSED | UNSUPPORTED

    @property
    def r(self) -> float | None:
        if self.status != "CLOSED":
            return None
        gross = sum(l.shares * ((l.price or 0) - self.entry) for l in self.legs if l.supported)
        return gross / (self.shares * (self.entry - self.stop))

    def r_slip(self, slip: float) -> float | None:
        if self.status != "CLOSED":
            return None
        gross = sum(l.shares * ((l.price or 0) - slip - (self.entry + slip)) for l in self.legs if l.supported)
        return gross / (self.shares * (self.entry - self.stop))


@dataclass
class Day:
    symbol: str
    day: date
    outcome: str = "NO_DATA"
    detail: str = ""
    first_qualified: datetime | None = None
    chart_outcome: str = ""
    chart_r: float | None = None
    quote_misses: list[str] = field(default_factory=list)
    trades: dict[str, Trade] = field(default_factory=dict)


_RANK = ["NO_DATA", "REJECTED", "NO_WICK", "UNDER_TRIGGER", "NEAR_MISS", "FILINGS_BLOCK", "CHART_QUALIFIED", "ENTERED"]
_STATE = {"WATCH_NO_DATA": "NO_DATA", "REJECTED": "REJECTED", "WATCH_NO_WICK": "NO_WICK",
          "WATCH_UNDER_TRIGGER": "UNDER_TRIGGER", "WATCH_NEAR_MISS": "NEAR_MISS"}


def _quote(row: dict[str, Any] | None, sizes_ok: bool) -> Quote | None:
    if not row:
        return None
    return Quote(row["bid"], row["ask"], row["bid_size"] if sizes_ok else None, row["ask_size"] if sizes_ok else None,
                 row["ts"], "SIP (historical)", "alpaca-sip-history")


class Backtest:
    def __init__(self, data: Any, calendar: Calendar, cfg: CheckConfig, filings: Callable[[str, date], str],
                 latency_seconds: int = 5, no_entry_minutes: int = 15,
                 sizes_in_shares: bool = True) -> None:
        self.sizes_in_shares = sizes_in_shares
        self.data, self.cal, self.cfg, self.filings = data, calendar, cfg, filings
        self.latency = timedelta(seconds=latency_seconds)
        self.no_entry = timedelta(minutes=no_entry_minutes)

    def quote_at(self, symbol: str, t: datetime) -> dict[str, Any] | None:
        rows = self.data.quotes(symbol, t - timedelta(minutes=2), t, limit=1, sort="desc")
        return rows[0] if rows else None

    def run_day(self, symbol: str, day: date) -> Day:
        out = Day(symbol, day)
        td, prev = self.cal.get(day), self.cal.previous(day)
        if td is None or prev is None:
            out.detail = "not a trading day"
            return out
        bars = self.data.bars(symbol, "15Min", prev.reg_open, td.reg_close)
        pc = prior_regular_close(bars, prev)
        reg = in_window(bars, td.reg_open, td.reg_close)
        if not reg or pc is None:
            out.detail = "no regular-session bars or no previous close"
            return out
        filings = self.filings(symbol, day)
        flags = Flags(halt="trading", filings=filings)  # halts are NOT checked historically
        sizes_ok = self.sizes_in_shares and day >= SIP_SHARES_FROM
        rank = 0
        for b in reg:
            t = b.ts + BAR + self.latency
            if t > td.reg_close - self.no_entry:
                break
            seen = [x for x in reg if x.ts + BAR <= t]
            ev = evaluate(symbol, "regular", t, seen, td.reg_close, pc[0], None, flags, self.cfg)
            label = _STATE.get(ev.state, "")
            if ev.state == "CHART_QUALIFIED":
                label = "CHART_QUALIFIED" if ev.reasons == ["no quote checked"] else "FILINGS_BLOCK"
            if label and _RANK.index(label) > rank:
                rank, out.detail = _RANK.index(label), "; ".join(ev.reasons)
            if label != "CHART_QUALIFIED":
                continue
            if out.first_qualified is None:
                out.first_qualified = t
                assert ev.chart_close is not None and ev.stop is not None and ev.target is not None
                out.chart_outcome, out.chart_r, _ = watch_outcome(reg, t, ev.chart_close, ev.stop, ev.target, td.reg_close)
            q = _quote(self.quote_at(symbol, t), sizes_ok)
            ev2 = evaluate(symbol, "regular", t, seen, td.reg_close, pc[0], q, flags, self.cfg)
            for arm in ARMS:
                d = ev2.arms[arm]
                if arm in out.trades:
                    continue
                if d.entered and d.entry is not None and ev2.stop is not None and ev2.target is not None:
                    tr = Trade(symbol, day, arm, t, d.entry, d.shares, ev2.stop, ev2.target, d.binding_cap)
                    self.exits(tr, td.reg_close)
                    out.trades[arm] = tr
                elif arm == "baseline":
                    out.quote_misses.append(f"{t:%H:%M}Z " + "; ".join(d.reasons))
            if len(out.trades) == len(ARMS):
                break
        out.outcome = "ENTERED" if out.trades else _RANK[rank]
        if not sizes_ok and out.outcome == "CHART_QUALIFIED":
            out.detail = ("quote sizes are not known to be shares (IEX, or SIP before 2025-11-03), "
                          "so size checks cannot pass")
        return out

    def _find(self, symbol: str, start: datetime, end: datetime, ok: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
        for q in self.data.quotes(symbol, start, end, limit=10000, sort="asc"):
            if q.get("bid") and q.get("bid_size") and ok(q):
                return q
        return None

    def exits(self, tr: Trade, reg_close: datetime) -> None:
        cutoff = reg_close - timedelta(minutes=self.cfg.cutoff_window_minutes)
        first = datetime.fromtimestamp(math.ceil(tr.entry_ts.timestamp() / 60) * 60, UTC)  # skip the entry minute
        mins: list[Bar] = [m for m in self.data.bars(tr.symbol, "1Min", first, cutoff) if m.ts >= first]
        remaining, stop, partial = tr.shares, tr.stop, False
        for m in mins:
            if m.ts >= cutoff:
                break
            target_live = not (tr.arm == "variant_b" and partial)
            if m.low <= stop:  # stop first when both are touched in the same minute
                q = self._find(tr.symbol, m.ts, m.ts + 5 * MINUTE,
                               lambda q: q["bid"] <= stop and q["bid_size"] >= remaining)
                if q is None:
                    tr.legs.append(Leg("STOP", remaining, None, m.ts, False, "no bid with size at or below the stop"))
                    tr.status = "UNSUPPORTED"
                    return
                tr.legs.append(Leg("STOP", remaining, q["bid"], q["ts"], True))
                tr.status = "CLOSED"
                return
            if target_live and m.high >= tr.target:
                n = tr.shares // 2 if tr.arm == "variant_b" else remaining
                q = self._find(tr.symbol, m.ts, m.ts + MINUTE, lambda q: q["bid"] >= tr.target and q["bid_size"] >= n)
                if q is None:
                    tr.legs.append(Leg("TARGET_TOUCH", 0, None, m.ts, False, "touched, but no bid at the target with size"))
                    continue
                tr.legs.append(Leg("PARTIAL" if tr.arm == "variant_b" else "TARGET", n, tr.target, q["ts"], True))
                remaining -= n
                if tr.arm == "variant_b":
                    partial, stop = True, tr.entry
                if remaining == 0:
                    tr.status = "CLOSED"
                    return
        q = self._find(tr.symbol, cutoff, reg_close, lambda q: q["bid_size"] >= remaining)
        if q is None:
            tr.legs.append(Leg("CUTOFF", remaining, None, cutoff, False, "no bid with size in the closing window"))
            tr.status = "UNSUPPORTED"
            return
        tr.legs.append(Leg("CUTOFF", remaining, q["bid"], q["ts"], True))
        tr.status = "CLOSED"


def read_list(path: str | Path) -> list[tuple[date, str]]:
    out = []
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                out.append((date.fromisoformat(row["date"].strip()), row["ticker"].strip().upper()))
            except (KeyError, ValueError):
                continue
    return out


def summarize(days: list[Day]) -> str:
    from statistics import mean

    lines = ["BACKTEST (quote-checked, regular session, Alpaca SIP history)",
             "Modeled results only. Not real fills, not advice, no claim of an edge.", ""]
    n = len(days)
    counts: dict[str, int] = {}
    for d in days:
        counts[d.outcome] = counts.get(d.outcome, 0) + 1
    lines.append(f"ticker-days tested: {n}")
    for k in _RANK[::-1]:
        if k in counts:
            lines.append(f"  {k:<16} {counts[k]}")
    chart = [d for d in days if d.first_qualified]
    if chart:
        oc: dict[str, int] = {}
        for d in chart:
            oc[d.chart_outcome] = oc.get(d.chart_outcome, 0) + 1
        rs = [d.chart_r for d in chart if d.chart_r is not None]
        lines += ["", f"CHART ONLY (what the chart did after first qualifying; ignores quotes): {len(chart)} setups",
                  "  " + ", ".join(f"{k} x{v}" for k, v in sorted(oc.items()))
                  + (f"   avg {mean(rs):+.2f}R vs the candle close" if rs else "")]
    for arm in ARMS:
        trades = [d.trades[arm] for d in days if arm in d.trades]
        closed = [t for t in trades if t.status == "CLOSED"]
        rs = [t.r for t in closed if t.r is not None]
        lines += ["", f"== {arm}: {len(trades)} quote-supported entries, {len(closed)} complete, "
                      f"{len(trades) - len(closed)} unsupported exits =="]
        if rs:
            srt = sorted(rs, reverse=True)
            wins = sum(1 for r in rs if r > 0)
            lines.append(f"  total {sum(rs):+.2f}R  avg {mean(rs):+.2f}R  win rate {wins / len(rs) * 100:.0f}%"
                         + (f"  | avg without top 3: {mean(srt[3:]):+.2f}R" if len(srt) > 3 else ""))
            for slip in (0.01, 0.02):
                ss = [t.r_slip(slip) for t in closed]
                lines.append(f"  slippage {slip:.2f}/share each side: avg {mean([s for s in ss if s is not None]):+.2f}R")
        for t in trades:
            legs = ", ".join(f"{l.kind} {l.shares}@{l.price}" if l.supported else f"{l.kind} unsupported" for l in t.legs)
            lines.append(f"  {t.day} {t.symbol:<6} {t.shares} sh @ {t.entry} stop {t.stop:.4f} tgt {t.target:.4f} -> "
                         f"{t.status} {'' if t.r is None else f'{t.r:+.2f}R'} [{legs}]")
    complete = max((sum(1 for d in days if a in d.trades and d.trades[a].status == "CLOSED") for a in ARMS), default=0)
    lines += ["", f"!! {complete} complete modeled trades. Fewer than 200-300 is too few to judge the strategy. !!",
              "Assumptions: halts not checked; entry at the ask 5s after the candle closes; target fills only if a "
              "bid at or above it showed enough size; stops fill at the first bid at or below the stop with enough size; "
              "the entry minute is skipped; fees not included; the ticker list itself may be biased (picked after the fact)."]
    return "\n".join(lines)


def write_csv(days: list[Day], folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / "trades.csv"
    with p.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["day", "symbol", "arm", "entry_time", "entry", "shares", "stop", "target", "cap", "status", "r", "legs"])
        for d in days:
            for t in d.trades.values():
                w.writerow([t.day, t.symbol, t.arm, t.entry_ts.isoformat(), t.entry, t.shares, t.stop, t.target, t.cap,
                            t.status, "" if t.r is None else f"{t.r:.4f}",
                            "; ".join(f"{l.kind}:{l.shares}@{l.price}:{'ok' if l.supported else 'unsupported'}" for l in t.legs)])
    q = folder / "days.csv"
    with q.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["day", "symbol", "outcome", "detail", "first_qualified", "chart_outcome", "chart_r", "quote_misses"])
        for d in days:
            w.writerow([d.day, d.symbol, d.outcome, d.detail, d.first_qualified.isoformat() if d.first_qualified else "",
                        d.chart_outcome, "" if d.chart_r is None else f"{d.chart_r:.4f}", " | ".join(d.quote_misses[:5])])
    return folder


def filings_as_of(edgar: Any, symbol: str, day: date, lookback_days: int) -> str:
    """EDGAR filing flag using only filings dated on or before `day` (no look-ahead)."""
    from .checkrun import classify_filings

    hit = edgar.lookup(symbol)
    if hit is None:
        return "unknown"
    sub = edgar.submissions(hit[0])
    recent = (sub.get("filings") or {}).get("recent") or {}
    keep = [i for i, d in enumerate(recent.get("filingDate") or []) if d <= day.isoformat()]
    trimmed = {k: [v[i] for i in keep] for k, v in recent.items() if isinstance(v, list)}
    return classify_filings({"filings": {"recent": trimmed}}, day, lookback_days)[0]


def run(pairs: list[tuple[date, str]], data: Any, calendar: Calendar, cfg: CheckConfig,
        filings: Callable[[str, date], str], log: Callable[[str], None] = print,
        sizes_in_shares: bool = True) -> list[Day]:
    bt = Backtest(data, calendar, cfg, filings, sizes_in_shares=sizes_in_shares)
    days: list[Day] = []
    for d, sym in pairs:
        try:
            res = bt.run_day(sym, d)
        except Exception as exc:  # one bad ticker-day must not stop the run
            res = Day(sym, d, "NO_DATA", f"data error: {type(exc).__name__}: {exc}"[:200])
        log(f"  {d} {sym:<6} {res.outcome:<16} {res.detail[:90]}")
        days.append(res)
    return days
