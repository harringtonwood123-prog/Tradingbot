"""Paper feed -> snapshot -> paper worker, end to end with fakes (nothing is sent)."""
from __future__ import annotations

from datetime import timedelta

import test_check as T
from wickfill.paper_feed import Feed, enroll, load_candidates, parse_halts
from wickfill.paper_snapshot import assess, pool
from wickfill.sessions import ET

HALTS = """\ufeff<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/">
<channel><item><ndaq:HaltDate>03/10/2026</ndaq:HaltDate><ndaq:IssueSymbol>HALT</ndaq:IssueSymbol>
<ndaq:ResumptionTradeTime /></item><item><ndaq:HaltDate>03/10/2026</ndaq:HaltDate><ndaq:IssueSymbol>BACK</ndaq:IssueSymbol>
<ndaq:ResumptionTradeTime>10:05:00</ndaq:ResumptionTradeTime></item></channel></rss>"""


class Data:
    def __init__(self, feed, clock):
        self.feed, self.clock = feed, clock

    def bars(self, sym, tf, start, end):
        return [b for b in T.PRIOR + T.CASE_A if start <= b.ts < end]

    def latest_quote(self, sym):
        return {"bid": 1.19, "ask": 1.20, "bid_size": 900, "ask_size": 500, "ts": self.clock() - timedelta(seconds=2)}

    def asset(self, sym):
        return {"exchange": "NASDAQ"}


class Edgar:
    def lookup(self, sym):
        return (1, "x")

    def submissions(self, cik):
        return {"filings": {"recent": {"form": [], "filingDate": [], "items": []}}}


class Clock:
    t = T.AS_OF - timedelta(seconds=20)

    def __call__(self):
        return self.t


def run(tmp_path, feed_name):
    clock = Clock()
    clock.t = T.AS_OF - timedelta(seconds=20)
    path = tmp_path / "c.json"
    enroll("TEST", 1.20, 20, 2_500_000, T.AS_OF - timedelta(minutes=5), "regular", path)
    feed = Feed(Data(feed_name, clock), T.CAL, Edgar(), halts=lambda: HALTS, clock=clock)
    feed.snapshot(load_candidates(path))  # first sighting of the bars
    clock.t = T.AS_OF + timedelta(seconds=10)
    snap = feed.snapshot(load_candidates(path))  # the new candle is first seen now
    first = assess(pool(snap["candidates"], clock.t, "regular")[0][0], snap["market"]["TEST"], clock.t, T.CAL)
    assert not first[0].arms["baseline"].entered  # a quote from before the signal is refused
    if feed_name == "sip":
        assert "quote predates signal or capture is stale" in first[3]
    clock.t += timedelta(seconds=15)
    snap = feed.snapshot(load_candidates(path))  # next cycle: a quote taken after the signal
    ranked, rejected = pool(snap["candidates"], clock.t, "regular")
    assert [r["symbol"] for r in ranked] == ["TEST"] and not rejected
    return assess(ranked[0], snap["market"]["TEST"], clock.t, T.CAL), snap


def test_sip_quote_in_shares_allows_provisional_entry(tmp_path):
    (ev, *_), snap = run(tmp_path, "sip")
    assert snap["market"]["TEST"]["status"]["halt"] == "trading"
    assert ev.state == "PAPER_ENTRY_PROVISIONAL" and ev.arms["baseline"].shares == 250


def test_iex_quote_unit_unknown_never_enters(tmp_path):
    (ev, *_rest), snap = run(tmp_path, "iex")
    assert snap["market"]["TEST"]["quote"]["size_unit"] == "unknown"
    assert not ev.arms["baseline"].entered


def test_halts_and_old_enrollments():
    from datetime import date
    assert parse_halts(HALTS, date(2026, 3, 10)) == {"HALT": "halted"}
    assert parse_halts(HALTS, date(2026, 3, 11)) == {}


def test_yesterdays_scanner_numbers_are_dropped(tmp_path):
    clock = Clock()
    clock.t = T.AS_OF
    path = tmp_path / "c.json"
    enroll("TEST", 1.2, 20, 3e6, T.AS_OF - timedelta(days=1), "regular", path)
    snap = Feed(Data("sip", clock), T.CAL, Edgar(), halts=lambda: HALTS, clock=clock).snapshot(load_candidates(path))
    assert snap["candidates"] == []


def test_halt_feed_down_means_unknown(tmp_path):
    clock = Clock()
    clock.t = T.AS_OF
    path = tmp_path / "c.json"
    enroll("TEST", 1.2, 20, 3e6, T.AS_OF - timedelta(minutes=1), "regular", path)

    def down():
        raise OSError("offline")

    snap = Feed(Data("sip", clock), T.CAL, Edgar(), halts=down, clock=clock).snapshot(load_candidates(path))
    assert snap["market"]["TEST"]["status"]["halt"] == "unknown"
