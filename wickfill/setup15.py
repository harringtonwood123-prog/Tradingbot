"""The current entry spec: 15-minute closed-bar wick reclaim with chart, flag
and quote gates. Pure functions: no I/O, no clock.

States, in order:
  SCREENED                 a candidate from a screener (input only)
  WATCH_NO_DATA            no fresh current-session closed bars, or the move cannot be verified
  WATCH_NO_WICK            no qualifying upper-wick candle in the chosen session
  WATCH_UNDER_TRIGGER      the wick exists but no later closed bar is strictly above its close
  WATCH_NEAR_MISS          chart just misses R:R or progress (kept as a watch row)
  REJECTED                 fails a hard chart rule or a skip-style flag
  CHART_QUALIFIED          chart passes; entry not supported yet (missing halt/filing check, no quote)
  QUOTE_UNSUPPORTED        a quote was checked and does not support the entry
  PAPER_ENTRY_PROVISIONAL  chart and a fresh quote support a modeled paper entry (never an order)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .models import Bar
from .sessions import BAR

ARMS = ("baseline", "variant_a", "variant_b")


@dataclass(frozen=True)
class Quote:
    bid: float | None
    ask: float | None
    bid_size: float | None
    ask_size: float | None
    ts: datetime | None  # when the venue showed it (UTC)
    venue: str = ""
    source: str = "manual"


@dataclass(frozen=True)
class Flags:
    halt: str = "unknown"  # trading | halted | unknown
    filings: str = "unknown"  # clear | dilution | reverse_split | unknown
    filings_detail: str = ""
    catalyst: str = "UNVERIFIED"


@dataclass
class CheckConfig:
    min_verified_change: float = 0.15
    min_rr: float = 1.5
    variant_a_min_rr: float = 2.0
    max_progress: float = 0.60
    min_stop_pct: float = 0.02
    near_miss_min_rr: float = 1.0
    near_miss_max_progress: float = 0.80
    wick_min_ratio: float = 0.50
    wick_min_pct: float = 0.04
    cash_cap: float = 300.0
    risk_cap: float = 30.0
    stale_bar_minutes: int = 30
    quote_max_age_seconds: int = 120
    cutoff_window_minutes: int = 10
    issuance_lookback_days: int = 30
    require_halt_check: bool = True
    require_filing_check: bool = True


@dataclass
class ArmDecision:
    arm: str
    state: str
    reasons: list[str] = field(default_factory=list)
    entry: float | None = None  # the ask
    rr: float | None = None
    progress: float | None = None
    stop_pct: float | None = None
    shares: int = 0
    binding_cap: str = ""

    @property
    def entered(self) -> bool:
        return self.state == "PAPER_ENTRY_PROVISIONAL"


@dataclass
class Evaluation:
    symbol: str
    session: str
    as_of: datetime
    state: str
    reasons: list[str] = field(default_factory=list)
    last_bar: Bar | None = None
    prior_close: float | None = None
    verified_change: float | None = None
    wick: Bar | None = None
    trigger: float | None = None
    target: float | None = None
    reclaim: Bar | None = None
    stop: float | None = None
    chart_close: float | None = None
    chart_rr: float | None = None
    chart_progress: float | None = None
    chart_stop_pct: float | None = None
    flags: Flags = field(default_factory=Flags)
    quote: Quote | None = None
    arms: dict[str, ArmDecision] = field(default_factory=dict)


# ---------------------------------------------------------------------------

def is_upper_wick(b: Bar, cfg: CheckConfig) -> bool:
    rng = b.high - b.low
    wick = b.high - b.close
    return rng > 0 and b.close > 0 and wick >= cfg.wick_min_ratio * rng and wick >= cfg.wick_min_pct * b.close


def pick_wick(bars: list[Bar], cfg: CheckConfig) -> Bar | None:
    """The qualifying wick candle with the highest high; ties keep the earlier bar."""
    best: Bar | None = None
    for b in bars:
        if is_upper_wick(b, cfg) and (best is None or b.high > best.high):
            best = b
    return best


def find_reclaim(after: list[Bar], trigger: float) -> tuple[Bar | None, float | None]:
    """Latest confirmed reclaim: the first closed bar strictly above the trigger
    since the level was last lost. Returns (reclaim bar, stop) where the stop is
    the lowest low from that reclaim through the latest bar. A close equal to
    the trigger does not count as above."""
    start: int | None = None
    for i, b in enumerate(after):
        if b.close > trigger:
            if start is None:
                start = i
        else:
            start = None
    if start is None:
        return None, None
    return after[start], min(b.low for b in after[start:])


def metrics(entry: float, stop: float, trigger: float, target: float) -> tuple[float | None, float | None, float | None]:
    """(rr, progress, stop_pct) using unrounded values; None where undefined."""
    risk = entry - stop
    denom = target - trigger
    rr = (target - entry) / risk if risk > 0 else None
    progress = (entry - trigger) / denom if denom > 0 else None
    stop_pct = risk / entry if entry > 0 and risk > 0 else None
    return rr, progress, stop_pct


def chart_gate(entry: float, stop: float, trigger: float, target: float, min_rr: float,
               cfg: CheckConfig) -> tuple[str, list[str]]:
    """'PASS', 'NEAR_MISS' or 'REJECT' with reasons."""
    if entry >= target:
        return "REJECT", [f"entry {entry:.4f} is at or above target {target:.4f}"]
    if stop >= entry:
        return "REJECT", [f"stop {stop:.4f} is at or above entry {entry:.4f}"]
    if target - trigger <= 0:
        return "REJECT", ["target not above trigger"]
    rr, progress, stop_pct = metrics(entry, stop, trigger, target)
    assert rr is not None and progress is not None and stop_pct is not None
    reasons: list[str] = []
    near = True
    if stop_pct < cfg.min_stop_pct:
        reasons.append(f"stop distance {stop_pct * 100:.2f}% is under {cfg.min_stop_pct * 100:.0f}%")
        near = False
    if rr < min_rr:
        reasons.append(f"R:R {rr:.2f} is under {min_rr}")
        near = near and rr >= cfg.near_miss_min_rr
    if progress > cfg.max_progress:
        reasons.append(f"progress {progress * 100:.0f}% is over {cfg.max_progress * 100:.0f}%")
        near = near and progress <= cfg.near_miss_max_progress
    if not reasons:
        return "PASS", []
    return ("NEAR_MISS" if near else "REJECT"), reasons


def plan_shares(ask: float, stop: float, cfg: CheckConfig) -> tuple[int, str]:
    cash = math.floor(cfg.cash_cap / ask)
    risk = math.floor(cfg.risk_cap / (ask - stop)) if ask > stop else 0
    return (cash, "cash cap") if cash <= risk else (risk, "risk cap")


def quote_problems(q: Quote | None, as_of: datetime, cfg: CheckConfig) -> list[str]:
    """Reasons a quote cannot be used at all (empty = usable)."""
    if q is None:
        return ["no quote checked"]
    out: list[str] = []
    if q.bid is None or q.ask is None or q.bid <= 0 or q.ask <= 0:
        out.append("quote missing bid or ask")
    elif q.bid > q.ask:
        out.append(f"crossed quote (bid {q.bid} above ask {q.ask})")
    if q.bid_size is None or q.ask_size is None:
        out.append("quote missing displayed size")
    if q.ts is None:
        out.append("quote has no timestamp")
    else:
        age = (as_of - q.ts).total_seconds()
        if age < -5:
            out.append("quote time is after the check time")
        elif age > cfg.quote_max_age_seconds:
            out.append(f"quote is {age:.0f}s old (limit {cfg.quote_max_age_seconds}s)")
    return out


def quote_gate(ev: Evaluation, q: Quote | None, min_rr: float, arm: str, cfg: CheckConfig) -> ArmDecision:
    d = ArmDecision(arm, "QUOTE_UNSUPPORTED")
    probs = quote_problems(q, ev.as_of, cfg)
    if probs:
        d.reasons = probs
        return d
    assert q is not None and q.ask is not None and q.bid is not None and q.ask_size is not None
    assert ev.trigger is not None and ev.stop is not None and ev.target is not None
    d.entry = q.ask
    d.rr, d.progress, d.stop_pct = metrics(q.ask, ev.stop, ev.trigger, ev.target)
    if q.bid < ev.trigger:
        d.reasons.append(f"bid {q.bid} is below the reclaimed level {ev.trigger:.4f}")
    status, reasons = chart_gate(q.ask, ev.stop, ev.trigger, ev.target, min_rr, cfg)
    if status != "PASS":
        d.reasons += [f"at the ask: {r}" for r in reasons]
    if not d.reasons:
        d.shares, d.binding_cap = plan_shares(q.ask, ev.stop, cfg)
        if d.shares < 1:
            d.reasons.append("planned size is zero")
        elif arm == "variant_b" and d.shares < 2:
            d.reasons.append("one-share lot is untestable for the half-exit arm")
        elif q.ask_size < d.shares:
            d.reasons.append(f"displayed ask size {q.ask_size:g} is under the planned {d.shares} shares")
    if not d.reasons:
        d.state = "PAPER_ENTRY_PROVISIONAL"
    return d


def evaluate(symbol: str, session: str, as_of: datetime, session_bars: list[Bar], session_end: datetime,
             prior_close: float | None, quote: Quote | None, flags: Flags, cfg: CheckConfig) -> Evaluation:
    """`session_bars` must be this trading day's CLOSED 15m bars for the chosen
    session only, oldest first."""
    ev = Evaluation(symbol, session, as_of, "WATCH_NO_DATA", flags=flags, quote=quote, prior_close=prior_close)

    def finish(state: str, *reasons: str) -> Evaluation:
        ev.state = state
        ev.reasons += list(reasons)
        for arm in ARMS:
            ev.arms.setdefault(arm, ArmDecision(arm, state, list(ev.reasons)))
        return ev

    if as_of >= session_end and session == "regular":
        ev.reasons.append("after the regular-session cutoff: no new entries")
    if not session_bars:
        return finish("WATCH_NO_DATA", f"no closed {session} 15m bars for this trading day")
    last = session_bars[-1]
    ev.last_bar = last
    age_min = (as_of - (last.ts + BAR)).total_seconds() / 60
    if as_of < session_end and age_min > cfg.stale_bar_minutes:
        return finish("WATCH_NO_DATA", f"latest closed bar ended {age_min:.0f} minutes ago (stale or no trades)")
    if prior_close is None:
        return finish("WATCH_NO_DATA", "previous regular close unknown: move cannot be verified")
    ev.verified_change = last.close / prior_close - 1
    if ev.verified_change < cfg.min_verified_change - 1e-9:  # tolerance for float rounding
        return finish("REJECTED", f"verified change {ev.verified_change * 100:+.2f}% vs previous regular close "
                                  f"is under {cfg.min_verified_change * 100:.0f}% (screener field may be stale)")

    wick = pick_wick(session_bars, cfg)
    if wick is None:
        return finish("WATCH_NO_WICK", "no 15m candle with a wick of at least half its range and 4% of its close")
    ev.wick, ev.trigger, ev.target = wick, wick.close, wick.high
    after = [b for b in session_bars if b.ts > wick.ts]
    reclaim, stop = find_reclaim(after, wick.close)
    if reclaim is None or stop is None:
        return finish("WATCH_UNDER_TRIGGER", f"no closed bar strictly above {wick.close:.4f} since the level was last lost")
    ev.reclaim, ev.stop, ev.chart_close = reclaim, stop, last.close
    ev.chart_rr, ev.chart_progress, ev.chart_stop_pct = metrics(last.close, stop, wick.close, wick.high)

    status, reasons = chart_gate(last.close, stop, wick.close, wick.high, cfg.min_rr, cfg)
    if status == "REJECT":
        return finish("REJECTED", *reasons)
    if status == "NEAR_MISS":
        return finish("WATCH_NEAR_MISS", *reasons)
    if flags.filings in ("dilution", "reverse_split"):
        return finish("REJECTED", f"skip flag: {flags.filings.replace('_', ' ')} {flags.filings_detail}".strip())
    if flags.halt == "halted":
        return finish("QUOTE_UNSUPPORTED", "security is halted")
    if ev.reasons:  # after the cutoff
        return finish("CHART_QUALIFIED")

    blockers: list[str] = []
    if cfg.require_halt_check and flags.halt != "trading":
        blockers.append("halt status not checked")
    if cfg.require_filing_check and flags.filings != "clear":
        blockers.append("filings not checked for recent issuance or reverse split")
    if blockers or quote is None:
        if quote is None:
            blockers.append("no quote checked")
        return finish("CHART_QUALIFIED", *blockers)

    a_status, a_reasons = chart_gate(last.close, stop, wick.close, wick.high, cfg.variant_a_min_rr, cfg)
    for arm in ARMS:
        if arm == "variant_a" and a_status != "PASS":
            ev.arms[arm] = ArmDecision(arm, "WATCH_NEAR_MISS", ["filter skip at the close: " + "; ".join(a_reasons)])
            continue
        ev.arms[arm] = quote_gate(ev, quote, cfg.variant_a_min_rr if arm == "variant_a" else cfg.min_rr, arm, cfg)
    base = ev.arms["baseline"]
    ev.state = base.state
    ev.reasons += base.reasons
    return ev
