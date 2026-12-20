"""Read-only evaluation report over the paper ledger. Prospective rows only by
default; replay rows are never mixed into results."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from statistics import mean
from typing import Any

from .ledger import Ledger
from .setup15 import ARMS

SAMPLE_GOAL = (200, 300)
SLIPPAGE = (0.01, 0.02, 0.05)


@dataclass
class Trip:
    position_id: int
    setup_id: int
    arm: str
    symbol: str
    session: str
    entry: float
    shares: int
    initial_stop: float
    legs: list[tuple[int, float]]  # (filled shares, bid) for supported legs

    @property
    def risk_dollars(self) -> float:
        return self.shares * (self.entry - self.initial_stop)

    def gross(self, slip: float = 0.0) -> float:
        return sum(n * ((p - slip) - (self.entry + slip)) for n, p in self.legs)

    def r(self, slip: float = 0.0, fees: float = 0.0) -> float:
        return (self.gross(slip) - fees) / self.risk_dollars


def fees_for(trip: Trip, fees: Any) -> float:
    sold = sum(n for n, _ in trip.legs)
    notional = sum(n * p for n, p in trip.legs)
    total = fees.commission_per_order * (1 + len(trip.legs))
    total += fees.per_share * (trip.shares + sold)
    total += fees.sec_fee_rate * notional
    for n, _ in trip.legs:
        taf = fees.taf_per_share * n
        total += min(taf, fees.taf_max_per_trade) if fees.taf_max_per_trade else taf
    return total


@dataclass
class ArmStats:
    arm: str
    entries: int = 0
    complete: list[Trip] = field(default_factory=list)
    open_: int = 0
    unsupported: dict[str, int] = field(default_factory=dict)
    supported_legs: int = 0
    unsupported_legs: int = 0


def load(ledger: Ledger, mode: str = "prospective") -> tuple[dict[str, ArmStats], dict[str, Any]]:
    stats = {a: ArmStats(a) for a in ARMS}
    pos = ledger.rows("SELECT * FROM positions WHERE mode=?", (mode,))
    for p in pos:
        s = stats[p["arm"]]
        s.entries += 1
        legs = ledger.rows("SELECT * FROM legs WHERE position_id=? ORDER BY id", (p["id"],))
        sup = [(int(l["filled"]), float(l["price"])) for l in legs if l["supported"] and l["filled"]]
        s.supported_legs += len(sup)
        s.unsupported_legs += sum(1 for l in legs if not l["supported"])
        if p["status"] == "CLOSED":
            s.complete.append(Trip(p["id"], p["setup_id"], p["arm"], p["symbol"], p["session"], p["entry"],
                                   p["shares"], p["initial_stop"], sup))
        elif p["status"] == "OPEN":
            s.open_ += 1
        else:
            reason = p["unsupported_reason"] or "unsupported"
            s.unsupported[reason] = s.unsupported.get(reason, 0) + 1
    extra: dict[str, Any] = {}
    extra["setups"] = ledger.rows("SELECT COUNT(*) n FROM setups WHERE mode=?", (mode,))[0]["n"]
    extra["observations"] = ledger.rows("SELECT COUNT(*) n FROM observations WHERE mode=?", (mode,))[0]["n"]
    # Variant A per enrolled opportunity: every setup with a baseline entry counts;
    # an A filter skip scores zero.
    base_setups = [r["setup_id"] for r in ledger.rows(
        "SELECT setup_id FROM positions WHERE mode=? AND arm='baseline'", (mode,))]
    a_trips = {t.setup_id: t for t in stats["variant_a"].complete}
    a_pos = {r["setup_id"]: r["status"] for r in ledger.rows(
        "SELECT setup_id, status FROM positions WHERE mode=? AND arm='variant_a'", (mode,))}
    scores: list[float] = []
    skips = unresolved = 0
    for sid in base_setups:
        if sid in a_trips:
            scores.append(a_trips[sid].r())
        elif sid not in a_pos:
            dec = ledger.rows("SELECT reasons FROM arm_decisions WHERE setup_id=? AND arm='variant_a'", (sid,))
            if dec and "filter skip" in " ".join(json.loads(dec[0]["reasons"] or "[]")):
                scores.append(0.0)
                skips += 1
            else:
                unresolved += 1
        else:
            unresolved += 1
    extra["variant_a_enrolled"] = (len(base_setups), skips, unresolved, scores)
    watch = ledger.rows("SELECT w.outcome, w.r FROM watch w JOIN setups s ON s.id=w.setup_id WHERE s.mode=?", (mode,))
    extra["watch"] = [(w["outcome"], w["r"]) for w in watch]
    return stats, extra


def _r_line(rs: list[float]) -> str:
    if not rs:
        return "no complete round trips"
    srt = sorted(rs, reverse=True)
    trimmed = srt[3:]
    wins = sum(1 for r in rs if r > 0)
    t = f"{mean(trimmed):+.2f}R avg without the top 3" if trimmed else "too few to drop the top 3"
    return (f"n={len(rs)}  total {sum(rs):+.2f}R  avg {mean(rs):+.2f}R  win rate {wins / len(rs) * 100:.0f}%  "
            f"| {t}")


def format_report(ledger: Ledger, fees: Any, mode: str = "prospective") -> str:
    stats, extra = load(ledger, mode)
    out = [f"PAPER LEDGER REPORT ({mode} rows only)",
           "Modeled results from quotes you supplied. Not real fills, not advice, no claim of an edge.",
           f"setups seen: {extra['setups']}   checks logged: {extra['observations']}", ""]
    complete_n = max(len(s.complete) for s in stats.values())
    if complete_n < SAMPLE_GOAL[0]:
        out.append(f"!! SAMPLE TOO SMALL: {complete_n} complete modeled round trips. The evaluation goal is "
                   f"{SAMPLE_GOAL[0]}-{SAMPLE_GOAL[1]}. Treat every number below as noise. !!")
        out.append("")
    for arm in ARMS:
        s = stats[arm]
        out.append(f"== {arm} ==")
        out.append(f"  provisional entries: {s.entries}   still open: {s.open_}   supported exit legs: "
                   f"{s.supported_legs}   unsupported legs: {s.unsupported_legs}")
        if s.unsupported:
            out.append("  unsupported (no realized R): " + ", ".join(f"{k} x{v}" for k, v in s.unsupported.items()))
        gross = [t.r() for t in s.complete]
        out.append("  gross R (entry ask -> supported exit bid): " + _r_line(gross))
        if fees.verified and s.complete:
            out.append("  net R after fees: " + _r_line([t.r(fees=fees_for(t, fees)) for t in s.complete]))
        else:
            out.append("  net R: UNVERIFIED (set fees.* from your broker's schedule and fees.verified: true)")
        for slip in SLIPPAGE:
            if s.complete:
                rs = [t.r(slip) for t in s.complete]
                out.append(f"  slippage {slip:.2f}/share each side: avg {mean(rs):+.2f}R  total {sum(rs):+.2f}R")
        by: dict[str, list[float]] = {}
        for t in s.complete:
            by.setdefault(t.session or "?", []).append(t.r())
        for sess, rs in sorted(by.items()):
            out.append(f"  {sess}: n={len(rs)} avg {mean(rs):+.2f}R")
        out.append("")
    n, skips, unresolved, scores = extra["variant_a_enrolled"]
    out.append(f"Variant A per enrolled opportunity: {n} baseline entries, {skips} A filter skips scored 0R, "
               f"{unresolved} unresolved" + (f", avg {mean(scores):+.2f}R over {len(scores)}" if scores else ""))
    if extra["watch"]:
        counts: dict[str, int] = {}
        for o, _ in extra["watch"]:
            counts[o] = counts.get(o, 0) + 1
        out.append("Watch rows graded from the tape only (not trades): " +
                   ", ".join(f"{k} x{v}" for k, v in sorted(counts.items())))
    return "\n".join(out)
