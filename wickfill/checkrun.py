"""Glue for the read-only `check` workflow: fetch 15m bars, the exchange
calendar, an optional quote and filing flags, then run the pure entry spec.

Nothing here places, routes or simulates sending an order. A "provisional
paper entry" is a ledger row that a later exit check grades.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .models import UTC, Bar
from .sessions import ET, Calendar, TradingDay, closed, in_window, prior_regular_close, session_of
from .setup15 import CheckConfig, Evaluation, Flags, Quote, evaluate

DILUTION_FORMS = ("424B",)
DILUTION_ITEMS = {"3.02": "unregistered sale of equity (8-K item 3.02)"}
SPLIT_ITEMS = {"5.03": "articles/bylaws amendment (8-K item 5.03), often a reverse split"}


def classify_filings(submissions: dict[str, Any], today: date, days: int) -> tuple[str, str]:
    """('dilution' | 'reverse_split' | 'clear', detail) from EDGAR's recent filings.
    Dilution wins over reverse split when both appear."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms, dates = recent.get("form") or [], recent.get("filingDate") or []
    items = recent.get("items") or [""] * len(forms)
    cutoff = today - timedelta(days=days)
    dil: list[str] = []
    split: list[str] = []
    for form, filed, item in zip(forms, dates, items):
        try:
            if date.fromisoformat(filed) < cutoff:
                continue
        except ValueError:
            continue
        if form.startswith(DILUTION_FORMS):
            dil.append(f"{form} {filed}")
        if form.startswith("8-K"):
            for code in str(item or "").split(","):
                code = code.strip()
                if code in DILUTION_ITEMS:
                    dil.append(f"8-K {code} {filed}")
                if code in SPLIT_ITEMS:
                    split.append(f"8-K {code} {filed}")
    if dil:
        return "dilution", ", ".join(dil[:4])
    if split:
        return "reverse_split", ", ".join(split[:4])
    return "clear", f"no 424B*, 8-K 3.02 or 8-K 5.03 in the last {days} days"


def headline_split(news: list[dict[str, Any]]) -> str:
    for n in news:
        if "reverse split" in str(n.get("headline", "")).lower() or "reverse stock split" in str(n.get("headline", "")).lower():
            return str(n.get("headline"))
    return ""


@dataclass
class CheckContext:
    day: TradingDay | None
    session: str
    session_end: datetime | None
    cutoff: datetime | None
    bars: list[Bar] = field(default_factory=list)  # all closed 15m bars fetched
    notes: list[str] = field(default_factory=list)


def pick_session(as_of: datetime, td: TradingDay, wanted: str | None) -> str:
    if wanted:
        return wanted
    s = session_of(as_of, td)
    if s == "afterhours" or s is None:
        # After the bell the default check is the regular session (no new entries after the cutoff).
        return "premarket" if as_of < td.pre_open else "regular"
    return s


def cutoff_for(td: TradingDay, session: str) -> datetime:
    """Modeled positions are flat by the regular close; after-hours ones by the after-hours close."""
    return td.post_close if session == "afterhours" else td.reg_close


def run_check(symbol: str, as_of: datetime, alpaca: Any, calendar: Calendar, quote: Quote | None,
              flags: Flags, cfg: CheckConfig, wanted_session: str | None = None,
              bars_delay_minutes: int = 0) -> tuple[Evaluation, CheckContext]:
    local_day = as_of.astimezone(ET).date()
    td = calendar.get(local_day)
    if td is None:
        ctx = CheckContext(None, wanted_session or "regular", None, None, notes=[f"{local_day} is not a trading day"])
        ev = evaluate(symbol, ctx.session, as_of, [], as_of + timedelta(days=1), None, quote, flags, cfg)
        ev.reasons.insert(0, f"{local_day} is not a trading day")
        return ev, ctx
    session = pick_session(as_of, td, wanted_session)
    start, end = td.session_window(session)
    ctx = CheckContext(td, session, end, cutoff_for(td, session))
    if not td.verified:
        ctx.notes.append("exchange calendar unavailable: weekday guess, holidays and early closes NOT verified")
    prev = calendar.previous(local_day)
    fetch_from = prev.reg_open if prev else td.pre_open - timedelta(days=4)
    data_end = min(as_of - timedelta(minutes=bars_delay_minutes), td.post_close)
    bars = alpaca.bars(symbol, "15Min", fetch_from, data_end) if data_end > fetch_from else []
    if bars_delay_minutes:
        ctx.notes.append(f"bars are delayed {bars_delay_minutes} minutes by the data plan")
    ctx.bars = closed(bars, as_of)
    session_bars = in_window(ctx.bars, start, end)
    pc = prior_regular_close(ctx.bars, prev)
    prior = pc[0] if pc else None
    ev = evaluate(symbol, session, as_of, session_bars, end, prior, quote, flags, cfg)
    return ev, ctx


def auto_flags(symbol: str, edgar: Any, alpaca: Any, today: date, cfg: CheckConfig, halt: str) -> tuple[Flags, list[str]]:
    """Filing flags from EDGAR plus a headline check. Missing data stays 'unknown' (fails closed)."""
    notes: list[str] = []
    filings, detail = "unknown", ""
    if edgar is None:
        notes.append("filings: SEC_USER_AGENT not set, so filings were not checked")
    else:
        try:
            hit = edgar.lookup(symbol)
            if hit is None:
                notes.append("filings: ticker not found at the SEC")
            else:
                filings, detail = classify_filings(edgar.submissions(hit[0]), today, cfg.issuance_lookback_days)
        except Exception as exc:  # network or parse errors leave the check unknown
            notes.append(f"filings: SEC request failed ({type(exc).__name__})")
    if filings in ("clear", "unknown") and alpaca is not None:
        try:
            since = datetime.combine(today - timedelta(days=cfg.issuance_lookback_days), datetime.min.time(), UTC)
            h = headline_split(alpaca.news(symbol, since, 50))
            if h:
                filings, detail = "reverse_split", f"headline: {h}"
        except Exception as exc:
            notes.append(f"news: request failed ({type(exc).__name__})")
    return Flags(halt=halt, filings=filings, filings_detail=detail), notes


def _fmt_t(ts: datetime | None, tz: Any) -> str:
    if ts is None:
        return "-"
    return f"{ts.astimezone(ET):%H:%M} ET / {ts.astimezone(tz):%H:%M %Z}"


def format_evaluation(ev: Evaluation, ctx: CheckContext, tz: Any, data_label: str) -> str:
    def px(v: float | None) -> str:
        return "-" if v is None else f"{v:.4f}"

    lines = [f"{ev.symbol}  [{ev.session}]  as of {_fmt_t(ev.as_of, tz)}   STATE: {ev.state}",
             f"  data: {data_label}"]
    if ev.verified_change is not None:
        lines.append(f"  verified change vs previous regular close {px(ev.prior_close)}: {ev.verified_change * 100:+.2f}%")
    if ev.wick is not None:
        lines.append(f"  wick bar {_fmt_t(ev.wick.ts, tz)}: trigger (close) {px(ev.trigger)}  target (high) {px(ev.target)}")
    if ev.reclaim is not None:
        lines.append(f"  reclaim bar {_fmt_t(ev.reclaim.ts, tz)}  stop (lowest low since) {px(ev.stop)}")
    if ev.chart_rr is not None:
        lines.append(f"  at the bar close {px(ev.chart_close)}: R:R {ev.chart_rr:.2f}  progress "
                     f"{(ev.chart_progress or 0) * 100:.0f}%  stop distance {(ev.chart_stop_pct or 0) * 100:.1f}%")
    f = ev.flags
    lines.append(f"  halt: {f.halt}   filings: {f.filings} {f.filings_detail}".rstrip())
    lines.append(f"  catalyst: {f.catalyst} (read the news yourself)")
    q = ev.quote
    if q is not None:
        lines.append(f"  quote ({q.source}, {q.venue or 'venue ?'}): bid {q.bid} x {q.bid_size}  ask {q.ask} x "
                     f"{q.ask_size}  at {_fmt_t(q.ts, tz)}")
    for r in ev.reasons:
        lines.append(f"  - {r}")
    for arm, d in ev.arms.items():
        if d.state == ev.state and d.reasons == ev.reasons and not d.entered:
            continue
        extra = ""
        if d.entered:
            extra = f"  {d.shares} shares at the ask {d.entry} ({d.binding_cap} binds)"
        elif d.rr is not None:
            extra = f"  R:R at the ask {d.rr:.2f}"
        lines.append(f"  {arm}: {d.state}{extra}")
        for r in d.reasons:
            lines.append(f"      - {r}")
    for n in ctx.notes:
        lines.append(f"  note: {n}")
    if ev.state == "PAPER_ENTRY_PROVISIONAL":
        lines.append("  This is a modeled paper entry in the ledger. No order was sent anywhere.")
    return "\n".join(lines)
