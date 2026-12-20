"""Modeled exits for open provisional paper positions. Pure functions.

A modeled exit needs a supported bid at the time the exit condition is true.
A stop or target that the tape touched between snapshots is recorded as an
unsupported touch; a later quote never backfills it. If no quote exists in the
regular-close window, the cutoff exit is unsupported.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .models import Bar
from .sessions import BAR
from .setup15 import CheckConfig, Quote, quote_problems


@dataclass
class Position:
    id: int
    symbol: str
    arm: str
    entry_ts: datetime
    entry: float  # ask at entry
    shares: int
    remaining: int
    stop: float  # current modeled stop
    initial_stop: float
    target: float
    cutoff: datetime  # regular-session close (UTC)
    status: str = "OPEN"  # OPEN | CLOSED | UNSUPPORTED
    partial_done: bool = False
    last_bar_end: datetime | None = None
    unsupported_reason: str = ""


@dataclass
class Leg:
    kind: str  # STOP | TARGET | PARTIAL | CUTOFF
    intended: float  # the level that triggered the leg
    requested: int
    filled: int
    price: float | None  # supported bid, if any
    supported: bool
    reason: str
    tape_time: datetime | None = None
    quote: Quote | None = None
    observed_at: datetime | None = None


@dataclass
class ExitResult:
    position: Position
    legs: list[Leg] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _sell(pos: Position, kind: str, level: float, shares: int, q: Quote, as_of: datetime) -> Leg:
    assert q.bid is not None and q.bid_size is not None
    if q.bid_size < shares:
        return Leg(kind, level, shares, 0, None, False,
                   f"displayed bid size {q.bid_size:g} is under the {shares} shares to sell", quote=q, observed_at=as_of)
    return Leg(kind, level, shares, shares, q.bid, True, "supported by a fresh bid with size", quote=q, observed_at=as_of)


def evaluate_exit(pos: Position, bars: list[Bar], quote: Quote | None, as_of: datetime,
                  cfg: CheckConfig) -> ExitResult:
    """`bars`: closed 15m bars (any session) for the symbol, oldest first."""
    p = replace(pos)
    res = ExitResult(p)
    if p.status != "OPEN":
        return res
    since = p.last_bar_end or p.entry_ts
    window_start = p.cutoff - timedelta(minutes=cfg.cutoff_window_minutes)
    is_b = p.arm == "variant_b"

    # 1. Tape touches between snapshots: unsupported unless a quote at that time exists.
    for b in bars:
        end = b.ts + BAR
        if end <= since or end > as_of or b.ts >= p.cutoff:
            continue
        p.last_bar_end = end
        stop_hit = b.low <= p.stop
        target_live = not (is_b and p.partial_done)
        target_hit = target_live and b.high >= p.target
        if stop_hit:
            both = " (target also touched in the same bar: graded stop-first)" if target_hit else ""
            res.legs.append(Leg("STOP", p.stop, p.remaining, 0, None, False,
                                "stop touched on the tape between snapshots, no event-time quote" + both,
                                tape_time=b.ts, observed_at=as_of))
            p.status, p.unsupported_reason = "UNSUPPORTED", "stop touched between snapshots"
            return res
        if target_hit:
            if is_b:
                res.legs.append(Leg("PARTIAL", p.target, p.shares // 2, 0, None, False,
                                    "target touched between snapshots, no event-time quote: keep all shares "
                                    "and the original stop", tape_time=b.ts, observed_at=as_of))
                continue
            res.legs.append(Leg("TARGET", p.target, p.remaining, 0, None, False,
                                "target touched on the tape between snapshots, no event-time quote",
                                tape_time=b.ts, observed_at=as_of))
            p.status, p.unsupported_reason = "UNSUPPORTED", "target touched between snapshots"
            return res

    # 2. The quote at this check.
    probs = quote_problems(quote, as_of, cfg)
    if not probs and quote is not None and quote.bid is not None:
        bid = quote.bid
        if bid <= p.stop:
            leg = _sell(p, "STOP", p.stop, p.remaining, quote, as_of)
        elif bid >= p.target and not (is_b and p.partial_done):
            if is_b:
                leg = _sell(p, "PARTIAL", p.target, p.shares // 2, quote, as_of)
                if leg.supported:
                    res.legs.append(leg)
                    p.remaining -= leg.filled
                    p.stop = p.entry
                    p.partial_done = True
                    res.notes.append(f"sold {leg.filled} at {bid}; {p.remaining} carried with the stop at entry {p.entry}")
                else:
                    res.legs.append(leg)
                    res.notes.append("partial unsupported: keep all shares and the original stop")
                leg = None
            else:
                leg = _sell(p, "TARGET", p.target, p.remaining, quote, as_of)
        elif quote.ts is not None and window_start <= quote.ts < p.cutoff:
            leg = _sell(p, "CUTOFF", bid, p.remaining, quote, as_of)
        else:
            leg = None
        if leg is not None:
            res.legs.append(leg)
            if leg.supported:
                p.remaining -= leg.filled
                p.status = "CLOSED" if p.remaining == 0 else "OPEN"
            else:
                p.status, p.unsupported_reason = "UNSUPPORTED", leg.reason
            return res
    elif quote is not None:
        res.notes.append("quote not usable: " + "; ".join(probs))

    # 3. Past the cutoff with shares still open: the close exit had no supporting quote.
    if as_of >= p.cutoff and p.status == "OPEN":
        res.legs.append(Leg("CUTOFF", 0.0, p.remaining, 0, None, False,
                            "no supported quote in the regular-close window; an after-hours quote cannot replace it",
                            observed_at=as_of))
        p.status, p.unsupported_reason = "UNSUPPORTED", "no cutoff quote"
    return res


def watch_outcome(bars: list[Bar], first_seen: datetime, entry: float, stop: float, target: float,
                  cutoff: datetime) -> tuple[str, float | None, datetime | None]:
    """Tape-only grading of a watch row: TARGET_TOUCH, STOP_TOUCH, AMBIGUOUS_STOP_FIRST
    or CLOSE_MARK, with R relative to the reference entry. Not a trade result."""
    risk = entry - stop
    if risk <= 0:
        return "UNGRADABLE", None, None
    last: Bar | None = None
    for b in bars:
        if b.ts + BAR <= first_seen or b.ts >= cutoff:
            continue
        last = b
        hit_s, hit_t = b.low <= stop, b.high >= target
        if hit_s and hit_t:
            return "AMBIGUOUS_STOP_FIRST", -1.0, b.ts
        if hit_s:
            return "STOP_TOUCH", -1.0, b.ts
        if hit_t:
            return "TARGET_TOUCH", (target - entry) / risk, b.ts
    if last is None:
        return "NO_BARS", None, None
    return "CLOSE_MARK", (last.close - entry) / risk, last.ts
