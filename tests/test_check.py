"""Acceptance cases A-F from the build brief, plus ledger and report checks."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from wickfill.checkrun import classify_filings, run_check
from wickfill.config import FeeConfig
from wickfill.exits import Position, evaluate_exit
from wickfill.ledger import Ledger
from wickfill.models import UTC, Bar
from wickfill.report import format_report, load
from wickfill.sessions import ET, Calendar, closed
from wickfill.setup15 import CheckConfig, Flags, Quote, evaluate, plan_shares, quote_gate

DAY = date(2026, 3, 10)
PREV = date(2026, 3, 9)
CFG = CheckConfig()
OK = Flags(halt="trading", filings="clear")


def et(d: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm, ss), ET).astimezone(UTC)


def bar(hh: int, mm: int, o: float, h: float, l: float, c: float, d: date = DAY) -> Bar:
    return Bar(et(d, hh, mm), o, h, l, c, 10_000)


CAL = Calendar.from_alpaca([{"date": PREV.isoformat(), "open": "09:30", "close": "16:00"},
                            {"date": DAY.isoformat(), "open": "09:30", "close": "16:00"}])
PRIOR = [bar(15, 45, 1.0, 1.01, 0.99, 1.00, PREV)]
CASE_A = [
    bar(9, 30, 1.05, 1.12, 1.04, 1.10),
    bar(9, 45, 1.20, 1.35, 1.10, 1.15),  # wick: low 1.10, close 1.15, high 1.35
    bar(10, 0, 1.15, 1.18, 1.12, 1.14),  # lost the level
    bar(10, 15, 1.14, 1.21, 1.13, 1.20),  # reclaim, close 1.20, low 1.13
]
AS_OF = et(DAY, 10, 30, 5)


def q(bid: float, ask: float, bs: float = 10_000, asz: float = 10_000, ts: datetime | None = AS_OF) -> Quote:
    return Quote(bid, ask, bs, asz, ts, "TEST", "manual")


class FakeAlpaca:
    feed = "iex"

    def __init__(self, bars: list[Bar]) -> None:
        self._bars = bars

    def bars(self, symbol: str, tf: str, start: datetime, end: datetime) -> list[Bar]:
        return [b for b in self._bars if start <= b.ts < end]


def check(bars: list[Bar], quote: Quote | None, flags: Flags = OK, as_of: datetime = AS_OF):
    ev, _ = run_check("TEST", as_of, FakeAlpaca(PRIOR + bars), CAL, quote, flags, CFG)
    return ev


# ---- Case A ----------------------------------------------------------------

def test_case_a_chart_levels():
    ev = check(CASE_A, None)
    assert ev.trigger == 1.15 and ev.target == 1.35 and ev.stop == 1.13
    assert ev.chart_rr == pytest.approx(0.15 / 0.07)  # ~2.14
    assert ev.chart_progress == pytest.approx(0.25)
    assert ev.state == "CHART_QUALIFIED" and "no quote checked" in ev.reasons


def test_case_a_ask_cuts_rr_to_watch():
    ev = check(CASE_A, q(1.21, 1.23))
    assert ev.state == "QUOTE_UNSUPPORTED"
    assert ev.arms["baseline"].rr == pytest.approx(1.20)


def test_case_a_cash_cap_and_displayed_size():
    ev = check(CASE_A, q(1.19, 1.20, asz=250))
    b = ev.arms["baseline"]
    assert ev.state == "PAPER_ENTRY_PROVISIONAL"
    assert (b.shares, b.binding_cap) == (250, "cash cap")
    ev = check(CASE_A, q(1.19, 1.20, asz=249))
    assert ev.state == "QUOTE_UNSUPPORTED"
    assert any("249" in r for r in ev.reasons)


# ---- Case B ----------------------------------------------------------------

def test_case_b_close_equal_to_trigger_is_not_a_reclaim():
    bars = CASE_A[:3] + [bar(10, 15, 1.14, 1.17, 1.13, 1.15)]
    assert check(bars, q(1.19, 1.20)).state == "WATCH_UNDER_TRIGGER"


# ---- Case C ----------------------------------------------------------------

def test_case_c_risk_cap_and_size_and_bid_under_trigger():
    shares, cap = plan_shares(0.25, 0.2241, CFG)
    assert cap == "risk cap" and shares == 1158  # floor(30 / 0.0259)
    ev = check(CASE_A, q(1.19, 1.20, asz=500))
    assert ev.state == "PAPER_ENTRY_PROVISIONAL"  # 250 needed, 500 shown
    ev = check(CASE_A, q(1.14, 1.20))
    assert ev.state == "QUOTE_UNSUPPORTED"
    assert any("below the reclaimed level" in r for r in ev.reasons)


# ---- Case D ----------------------------------------------------------------

def test_case_d_stale_screener_mover_is_rejected():
    bars = [bar(9, 30, 1.0, 1.01, 0.99, 1.0035)]
    ev = check(bars, q(1.00, 1.01), as_of=et(DAY, 9, 45, 5))
    assert ev.state == "REJECTED"
    assert ev.verified_change == pytest.approx(0.0035)


# ---- Case E ----------------------------------------------------------------

def _pos(arm: str, shares: int) -> Position:
    return Position(1, "TEST", arm, AS_OF, 1.20, shares, shares, 1.13, 1.13, 1.35, et(DAY, 16, 0))


def test_case_e_tape_touch_without_quote_is_unsupported():
    later = [bar(10, 30, 1.20, 1.36, 1.19, 1.30)]
    res = evaluate_exit(_pos("baseline", 250), later, None, et(DAY, 11, 0), CFG)
    assert res.position.status == "UNSUPPORTED"
    assert not res.legs[0].supported and res.legs[0].price is None


def test_case_e_variant_b_partial_supported():
    now = et(DAY, 10, 40)
    res = evaluate_exit(_pos("variant_b", 101), [], Quote(1.36, 1.37, 5000, 5000, now), now, CFG)
    p = res.position
    assert res.legs[0].filled == 50 and p.remaining == 51
    assert p.stop == 1.20 and p.partial_done and p.status == "OPEN"


def test_case_e_variant_b_partial_unsupported_keeps_all():
    now = et(DAY, 10, 40)
    res = evaluate_exit(_pos("variant_b", 101), [], Quote(1.36, 1.37, 10, 5000, now), now, CFG)
    p = res.position
    assert p.remaining == 101 and p.stop == 1.13 and not p.partial_done


# ---- Case F ----------------------------------------------------------------

def test_case_f_forming_bar_is_dropped():
    forming = bar(10, 30, 1.20, 1.40, 1.19, 1.38)
    assert forming not in closed(CASE_A + [forming], AS_OF)


def test_case_f_prior_day_only_is_no_data():
    assert check([], q(1.19, 1.20)).state == "WATCH_NO_DATA"


def test_case_f_wrong_ticker_or_no_bars():
    ev, _ = run_check("WRONG", AS_OF, FakeAlpaca([]), CAL, None, OK, CFG)
    assert ev.state == "WATCH_NO_DATA"


def test_case_f_halted_and_unknown_checks():
    assert check(CASE_A, q(1.19, 1.20), Flags(halt="halted", filings="clear")).state == "QUOTE_UNSUPPORTED"
    ev = check(CASE_A, q(1.19, 1.20), Flags())
    assert ev.state == "CHART_QUALIFIED"
    assert "halt status not checked" in ev.reasons


def test_case_f_quote_missing_time_or_size():
    assert check(CASE_A, q(1.19, 1.20, ts=None)).state == "QUOTE_UNSUPPORTED"
    assert check(CASE_A, Quote(1.19, 1.20, None, None, AS_OF)).state == "QUOTE_UNSUPPORTED"
    old = AS_OF - timedelta(minutes=5)
    assert check(CASE_A, q(1.19, 1.20, ts=old)).state == "QUOTE_UNSUPPORTED"


def test_case_f_missing_cutoff_quote_is_unsupported():
    res = evaluate_exit(_pos("baseline", 250), [], None, et(DAY, 16, 5), CFG)
    assert res.position.status == "UNSUPPORTED"
    assert res.legs[-1].kind == "CUTOFF" and not res.legs[-1].supported


def test_dilution_flag_rejects():
    ev = check(CASE_A, q(1.19, 1.20), Flags(halt="trading", filings="dilution"))
    assert ev.state == "REJECTED"


def test_variant_a_filter_skip():
    bars = CASE_A[:3] + [bar(10, 15, 1.14, 1.24, 1.13, 1.23)]  # R:R at close 0.12/0.10 = 1.2
    ev = check(bars, q(1.22, 1.23))
    assert ev.state == "WATCH_NEAR_MISS"
    bars = CASE_A[:3] + [bar(10, 15, 1.14, 1.22, 1.12, 1.21)]  # 0.14/0.09 = 1.56: baseline yes, A no
    ev = check(bars, q(1.20, 1.21))
    assert ev.arms["baseline"].entered
    assert ev.arms["variant_a"].state == "WATCH_NEAR_MISS"


def test_classify_filings():
    subs = {"filings": {"recent": {"form": ["424B5", "8-K"], "filingDate": ["2026-03-01", "2026-03-02"],
                                   "items": ["", "5.03"]}}}
    assert classify_filings(subs, DAY, 30)[0] == "dilution"
    subs["filings"]["recent"]["form"] = ["10-Q", "8-K"]
    assert classify_filings(subs, DAY, 30)[0] == "reverse_split"
    assert classify_filings(subs, DAY + timedelta(days=60), 30)[0] == "clear"


# ---- Ledger and report -------------------------------------------------------

def test_ledger_recheck_and_report(tmp_path):
    led = Ledger(tmp_path / "l.sqlite")
    ev = check(CASE_A, q(1.19, 1.20, asz=500))
    cutoff = et(DAY, 16, 0)
    sid, new, _ = led.record_check(ev, AS_OF, "prospective", "test", "fake", DAY.isoformat(), cutoff)
    sid2, new2, notes = led.record_check(ev, AS_OF, "prospective", "test", "fake", DAY.isoformat(), cutoff)
    assert new and not new2 and sid == sid2 and notes
    pos = led.open_positions("TEST")
    assert {p.arm for p in pos} == {"baseline", "variant_a", "variant_b"}
    now = et(DAY, 11, 0)
    for p in pos:
        res = evaluate_exit(p, [], Quote(1.36, 1.37, 5000, 5000, now), now, CFG)
        led.save_exit(res.position, res.legs)
    stats, extra = load(led)
    assert len(stats["baseline"].complete) == 1
    assert stats["baseline"].complete[0].r() == pytest.approx((1.36 - 1.20) / 0.07)
    text = format_report(led, FeeConfig())
    assert "SAMPLE TOO SMALL" in text and "UNVERIFIED" in text
    # replay rows never mix into prospective results
    led.record_check(check(CASE_A, q(1.19, 1.20)), AS_OF, "replay", "t", "f", "2026-03-11", cutoff)
    assert len(load(led)[0]["baseline"].complete) == 1


def test_evaluate_is_pure_and_quote_gate_uses_ask():
    ev = evaluate("X", "regular", AS_OF, CASE_A, et(DAY, 16, 0), 1.0, None, OK, CFG)
    d = quote_gate(ev, q(1.19, 1.20), 1.5, "baseline", CFG)
    assert d.entry == 1.20
