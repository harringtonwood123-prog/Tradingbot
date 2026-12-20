"""Local dashboard: renders, runs a check, and refuses foreign hosts and stale forms."""
from __future__ import annotations

import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import pytest

import test_check as T
import test_trading as TT
from wickfill import web
from wickfill.config import Config


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return T.AS_OF + timedelta(seconds=10)

    monkeypatch.setattr(web, "datetime", Now)
    app = web.App(Config(), alpaca_factory=lambda cfg: TT.FakeAlpaca(T.PRIOR + T.CASE_A))
    srv = web.HTTPServer(("127.0.0.1", 0), web.make_handler(app, 0))
    port = srv.server_address[1]
    srv.RequestHandlerClass = web.make_handler(app, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{port}"
    srv.shutdown()


def post(url, data):
    return urllib.request.urlopen(urllib.request.Request(url, urllib.parse.urlencode(data).encode())).read().decode()


def test_pages_render(server):
    _, base = server
    for path in ("/", "/ledger", "/report", "/worker"):
        assert "Wick Fill" in urllib.request.urlopen(base + path).read().decode()


def test_check_shows_verdict_and_chart(server):
    app, base = server
    html = post(base + "/check", {"token": app.token, "tickers": "TEST", "halt": "trading", "filings": "clear",
                                  "bid": "1.19", "ask": "1.20", "bid_size": "900", "ask_size": "500",
                                  "quote_time": "now", "venue": "Webull", "save": "on"})
    assert 'class="v BUY"' in html and "<svg" in html and "250 sh" in html
    assert "TEST" in urllib.request.urlopen(base + "/ledger").read().decode()
    html = post(base + "/check", {"token": app.token, "tickers": "TEST", "filings": "clear"})
    assert 'class="v WAIT"' in html


def test_rejects_bad_token_and_foreign_host(server):
    _, base = server
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/check", {"token": "nope", "tickers": "TEST"})
    assert e.value.code == 403
    req = urllib.request.Request(base + "/", headers={"Host": "evil.example:80"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403
