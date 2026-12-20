"""Live watchlist: refreshes, records only state changes, reuses bars, grades paper exits."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import timedelta

import test_check as T
import test_trading as TT
from test_web import server  # noqa: F401  (fixture)
from wickfill.config import Config
from wickfill.ledger import Ledger
from wickfill.live import LiveWatch


class QuoteAlpaca(TT.FakeAlpaca):
    calls = 0

    def __init__(self, bars, bid=1.19, ask=1.20):
        super().__init__(bars)
        self.bid, self.ask = bid, ask

    def bars(self, *a):
        QuoteAlpaca.calls += 1
        return super().bars(*a)

    def latest_quote(self, symbol):
        return {"bid": self.bid, "ask": self.ask, "bid_size": 900, "ask_size": 500, "ts": T.AS_OF, "venue": "IEX"}


class Clock:
    def __init__(self):
        self.t = T.AS_OF + timedelta(seconds=10)

    def __call__(self):
        return self.t


def make(tmp_path, data):
    cfg = Config()
    cfg.ledger_path = str(tmp_path / "l.sqlite")
    clock = Clock()
    lw = LiveWatch(cfg, lambda c: data, tmp_path / "w.json", clock)
    return lw, clock, cfg


def test_verdict_changes_with_halt_and_ledger_only_on_change(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    data = QuoteAlpaca(T.PRIOR + T.CASE_A)
    lw, clock, cfg = make(tmp_path, data)
    lw.add(["TEST"])
    lw.rows["TEST"].filings = (T.DAY, __import__("wickfill.setup15", fromlist=["Flags"]).Flags(filings="clear"), [])
    lw.refresh()
    r = lw.rows["TEST"]
    assert r.verdict == "WAIT" and r.changed_at is None  # halt not confirmed yet
    lw.refresh()  # throttled: no new ledger row
    lw.set_halt("TEST", "trading")
    clock.t += timedelta(seconds=20)
    lw.refresh()
    assert r.verdict == "BUY" and r.changed_at == clock.t
    led = Ledger(cfg.ledger_path)
    assert len(led.rows("SELECT * FROM observations")) == 2
    assert {p.arm for p in led.open_positions("TEST")} == {"baseline", "variant_a", "variant_b"}
    assert json.loads((tmp_path / "w.json").read_text()) == ["TEST"]


def test_bars_are_cached_between_quote_polls(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    QuoteAlpaca.calls = 0
    lw, clock, _ = make(tmp_path, QuoteAlpaca(T.PRIOR + T.CASE_A))
    lw.add(["TEST"])
    lw.refresh()
    clock.t += timedelta(seconds=20)
    lw.refresh()
    assert QuoteAlpaca.calls == 1
    clock.t += timedelta(seconds=61)
    lw.refresh()
    assert QuoteAlpaca.calls == 2


def test_live_quote_grades_open_paper_position(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    from wickfill.setup15 import Flags
    data = QuoteAlpaca(T.PRIOR + T.CASE_A)
    lw, clock, cfg = make(tmp_path, data)
    lw.add(["TEST"])
    lw.rows["TEST"].filings = (T.DAY, Flags(filings="clear"), [])
    lw.set_halt("TEST", "trading")
    lw.refresh()
    clock.t += timedelta(seconds=20)
    data.latest_quote = lambda s: {"bid": 1.36, "ask": 1.37, "bid_size": 900, "ask_size": 900,
                                   "ts": clock.t, "venue": "IEX"}
    lw.refresh()
    led = Ledger(cfg.ledger_path)
    statuses = {r["arm"]: r["status"] for r in led.rows("SELECT arm, status FROM positions")}
    assert statuses["baseline"] == "CLOSED" and statuses["variant_b"] == "OPEN"
    assert any("TARGET" in n for n in lw.rows["TEST"].exit_notes)


def test_live_http_flow(server):  # noqa: F811
    app, base = server
    app.live._factory = lambda c: QuoteAlpaca(T.PRIOR + T.CASE_A)
    app.live.clock = lambda: T.AS_OF + timedelta(seconds=10)
    body = urllib.parse.urlencode({"token": app.token, "tickers": "TEST"}).encode()
    page = urllib.request.urlopen(urllib.request.Request(base + "/live/add", body)).read().decode()
    assert "<script nonce=" in page and "TEST" in page
    j = json.loads(urllib.request.urlopen(base + "/api/live").read())
    assert "TEST" in j["html"] and "<svg" in j["html"]


def test_enroll_from_live_tab(server):  # noqa: F811
    import os
    from wickfill.paper_feed import load_candidates
    from wickfill.web import parse_amount
    assert parse_amount("5.2M") == 5_200_000 and parse_amount("32%") == 32 and parse_amount("x") is None
    app, base = server
    app.live._factory = lambda c: QuoteAlpaca(T.PRIOR + T.CASE_A)
    app.live.clock = lambda: T.AS_OF
    body = urllib.parse.urlencode({"token": app.token, "tickers": "TEST", "price": "1.20", "change": "20",
                                   "volume": "2.5M"}).encode()
    page = urllib.request.urlopen(urllib.request.Request(base + "/live/add", body)).read().decode()
    rows = load_candidates()
    assert rows[0]["symbol"] == "TEST" and rows[0]["change"] == 0.2 and rows[0]["volume"] == 2_500_000
    assert rows[0]["session"] == "regular" and "paper</span>" in page
