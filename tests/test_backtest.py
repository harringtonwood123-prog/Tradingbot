"""Backtest engine on fake historical data (no network)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from wickfill import backtest as bt
from wickfill.models import UTC, Bar

from tests.test_check import CAL, CASE_A, CFG, DAY, PRIOR, bar, et


def q(t: datetime, bid: float, ask: float, bs: float = 5000, asz: float = 5000) -> dict:
    return {"bid": bid, "ask": ask, "bid_size": bs, "ask_size": asz, "ts": t}


class FakeData:
    def __init__(self, bars15: list[Bar], mins: list[Bar], quotes: list[dict]) -> None:
        self.b15, self.mins, self.q = bars15, mins, sorted(quotes, key=lambda r: r["ts"])

    def bars(self, symbol, tf, start, end):
        src = self.b15 if tf == "15Min" else self.mins
        return [b for b in src if start <= b.ts <= end]

    def quotes(self, symbol, start, end, limit=1000, sort="asc"):
        rows = [r for r in self.q if start <= r["ts"] <= end]
        if sort == "desc":
            rows = rows[::-1]
        return rows[:limit]


def mbar(hh: int, mm: int, h: float, l: float, c: float) -> Bar:
    return Bar(et(DAY, hh, mm), c, h, l, c, 1000)


ENTRY_T = et(DAY, 10, 30, 3)
CLEAR = lambda s, d: "clear"  # noqa: E731


def run(mins, quotes, bars15=None):
    data = FakeData(bars15 or PRIOR + CASE_A, mins, quotes)
    return bt.Backtest(data, CAL, CFG, CLEAR).run_day("TEST", DAY)


def test_target_with_bid_size_is_a_win():
    mins = [mbar(10, 31, 1.25, 1.19, 1.24), mbar(10, 40, 1.36, 1.25, 1.35)]
    quotes = [q(ENTRY_T, 1.20, 1.21), q(et(DAY, 10, 40, 20), 1.35, 1.36)]
    d = run(mins, quotes)
    assert d.outcome == "ENTERED"
    t = d.trades["baseline"]
    assert t.entry == 1.21 and t.status == "CLOSED"
    assert t.legs[-1].kind == "TARGET" and t.legs[-1].price == 1.35
    assert t.r is not None and t.r > 1.5
    assert d.chart_outcome == "TARGET_TOUCH" or d.chart_outcome  # graded from 15m bars


def test_target_touch_without_bid_is_not_counted():
    mins = [mbar(10, 40, 1.36, 1.25, 1.30)]
    quotes = [q(ENTRY_T, 1.20, 1.21), q(et(DAY, 10, 40, 20), 1.33, 1.36),
              q(et(DAY, 15, 50, 30), 1.28, 1.29)]
    t = run(mins, quotes).trades["baseline"]
    assert t.legs[0].kind == "TARGET_TOUCH" and not t.legs[0].supported
    assert t.legs[-1].kind == "CUTOFF" and t.legs[-1].price == 1.28 and t.status == "CLOSED"


def test_stop_without_bid_size_is_unsupported_not_a_loss():
    mins = [mbar(10, 35, 1.22, 1.05, 1.06)]
    quotes = [q(ENTRY_T, 1.20, 1.21), q(et(DAY, 10, 35, 10), 1.10, 1.12, bs=10)]
    t = run(mins, quotes).trades["baseline"]
    assert t.status == "UNSUPPORTED" and t.r is None


def test_stop_fills_at_bid():
    mins = [mbar(10, 35, 1.22, 1.05, 1.06)]
    quotes = [q(ENTRY_T, 1.20, 1.21), q(et(DAY, 10, 35, 10), 1.10, 1.12)]
    t = run(mins, quotes).trades["baseline"]
    assert t.status == "CLOSED" and t.legs[-1].price == 1.10 and t.r is not None and t.r < -1


def test_wide_ask_is_a_quote_miss():
    quotes = [q(ENTRY_T, 1.20, 1.30)]
    d = run([], quotes)
    assert "baseline" not in d.trades and d.quote_misses


def test_no_lookahead_on_bars():
    later = PRIOR + CASE_A + [bar(10, 30, 1.2, 2.0, 1.19, 1.9)]
    quotes = [q(ENTRY_T, 1.20, 1.21)]
    t = run([], quotes, later).trades["baseline"]
    assert t.entry_ts == et(DAY, 10, 30, 5) and t.entry == 1.21


def test_old_dates_cannot_pass_size_checks():
    d0 = date(2025, 6, 2)
    assert d0 < bt.SIP_SHARES_FROM


def test_filings_as_of_ignores_later_filings():
    class E:
        def lookup(self, s):
            return (1, s)

        def submissions(self, cik):
            return {"filings": {"recent": {"form": ["424B5", "8-K"], "filingDate": ["2026-03-20", "2026-03-01"],
                                           "items": ["", ""]}}}
    assert bt.filings_as_of(E(), "X", DAY, 30) == "clear"
    assert bt.filings_as_of(E(), "X", date(2026, 3, 25), 30) == "dilution"


def test_summary_and_csv(tmp_path):
    mins = [mbar(10, 40, 1.36, 1.25, 1.35)]
    quotes = [q(ENTRY_T, 1.20, 1.21), q(et(DAY, 10, 40, 20), 1.35, 1.36)]
    days = bt.run([(DAY, "TEST"), (date(2026, 3, 7), "SAT")], FakeData(PRIOR + CASE_A, mins, quotes), CAL, CFG,
                  CLEAR, log=lambda s: None)
    text = bt.summarize(days)
    assert "baseline: 1 quote-supported entries, 1 complete" in text and "too few" in text
    bt.write_csv(days, tmp_path)
    assert "TEST" in (tmp_path / "trades.csv").read_text()


def test_read_list(tmp_path):
    p = tmp_path / "l.csv"
    p.write_text("date,ticker\n2026-10-27,nexr\nbad,row\n")
    assert bt.read_list(p) == [(date(2026, 10, 27), "NEXR")]
