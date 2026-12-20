"""Verdicts, hard limits and the guarded Webull order flow (all with fakes: nothing is sent)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import test_check as T
from wickfill import cli, cli_check
from wickfill.broker_webull import parse_quote
from wickfill.models import UTC
from wickfill.setup15 import Flags
from wickfill.trading import (LIVE_ENV, LIVE_ENV_VALUE, DayState, TradingConfig, buy_zone, client_ids,
                              combo_payload, plan_order, verdict)

FREE = DayState(broker_position=False, broker_open_order=False)


def buy_ev():
    return T.check(T.CASE_A, T.q(1.19, 1.20, asz=500))


def test_verdicts():
    assert verdict(buy_ev(), T.CFG)[0] == "BUY"
    assert verdict(T.check(T.CASE_A, T.q(1.21, 1.23)), T.CFG)[0] == "WAIT"
    under = T.CASE_A[:3] + [T.bar(10, 15, 1.14, 1.17, 1.13, 1.15)]
    assert verdict(T.check(under, None), T.CFG)[0] == "WAIT"
    assert verdict(T.check([T.bar(9, 30, 1, 1.01, .99, 1.0035)], None, as_of=T.et(T.DAY, 9, 45, 5)), T.CFG)[0] == "AVOID"


def test_buy_zone():
    lo, hi = buy_zone(buy_ev(), T.CFG)
    assert lo == pytest.approx(1.13 / 0.98)  # 2% minimum stop distance
    assert hi == pytest.approx(min((1.35 + 1.5 * 1.13) / 2.5, 1.15 + 0.6 * 0.20))


def test_plan_caps_and_payload():
    plan = plan_order(buy_ev(), "k", 300, FREE, TradingConfig(max_risk_per_trade=10))
    assert plan.ok and plan.shares == 142  # floor(10 / 0.07)
    assert "max risk per trade" in plan.capped_by
    legs = combo_payload(plan, TradingConfig())
    assert [l["combo_type"] for l in legs] == ["MASTER", "STOP_PROFIT", "STOP_LOSS"]
    assert legs[0]["limit_price"] == "1.20" and legs[1]["limit_price"] == "1.35" and legs[2]["stop_price"] == "1.13"
    assert all(l["quantity"] == "142" for l in legs)
    assert client_ids("k") == client_ids("k") != client_ids("k2")


@pytest.mark.parametrize("day,cfg,text", [
    (DayState(broker_position=False, broker_open_order=False, kill_file=True), TradingConfig(), "kill switch"),
    (FREE, TradingConfig(kill_switch=True), "kill switch"),
    (DayState(trades_today=3, broker_position=False, broker_open_order=False), TradingConfig(), "max trades"),
    (DayState(risk_committed_today=50, broker_position=False, broker_open_order=False), TradingConfig(), "daily loss"),
    (DayState(broker_position=True, broker_open_order=False), TradingConfig(), "averaging down"),
    (DayState(), TradingConfig(), "could not confirm"),
    (DayState(already_sent=True, broker_position=False, broker_open_order=False), TradingConfig(), "already sent"),
    (DayState(symbol_sent_today=True, broker_position=False, broker_open_order=False), TradingConfig(), "already traded"),
])
def test_blockers(day, cfg, text):
    plan = plan_order(buy_ev(), "k", 300, day, cfg)
    assert not plan.ok and any(text in b for b in plan.blockers)


def test_near_close_and_no_size_increase():
    assert not plan_order(buy_ev(), "k", 5, FREE, TradingConfig()).ok
    day = DayState(last_trade_risk=7.0, broker_position=False, broker_open_order=False)
    plan = plan_order(buy_ev(), "k", 300, day, TradingConfig())
    assert plan.shares == 100 and plan.risk <= 7.0 + 1e-9


def test_parse_quote_fails_closed():
    now = datetime(2026, 3, 10, 14, 30, tzinfo=UTC)
    q = parse_quote({"asks": [{"price": "1.20", "size": "500"}], "bids": [{"price": "1.19", "size": "900"}],
                     "quote_time": "1773153000000"}, now)
    assert (q.bid, q.ask, q.bid_size, q.ask_size) == (1.19, 1.20, 900, 500) and "venue" in q.venue
    empty = parse_quote({}, now)
    assert empty.bid is None and empty.ask is None


# ---- the command, end to end with fakes -------------------------------------------

class FakeAlpaca(T.FakeAlpaca):
    def calendar(self, s, e):
        return [{"date": T.PREV.isoformat(), "open": "09:30", "close": "16:00"},
                {"date": T.DAY.isoformat(), "open": "09:30", "close": "16:00"}]

    def news(self, *a):
        return []


class FakeWebull:
    sent: list = []

    @classmethod
    def from_env(cls):
        return cls()

    def quote(self, sym):
        return T.q(1.19, 1.20, asz=500, ts=T.AS_OF)

    def holds(self, sym):
        return False, False

    def preview(self, orders):
        return {"ok": True}

    def place(self, orders):
        FakeWebull.sent.append(orders)
        return {"order_id": "1"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(cli_check, "_alpaca", lambda cfg: FakeAlpaca(T.PRIOR + T.CASE_A))

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return T.AS_OF + timedelta(seconds=10)

    monkeypatch.setattr(cli_check, "datetime", Now)
    import wickfill.broker_webull as bw
    monkeypatch.setattr(bw, "Webull", FakeWebull)
    FakeWebull.sent = []
    (tmp_path / "config.yaml").write_text("trading:\n  live_enabled: true\n")
    return monkeypatch


def test_dry_run_sends_nothing(env, capsys):
    env.delenv(LIVE_ENV, raising=False)
    assert cli.main(["trade", "TEST", "--halt", "trading", "--filings", "clear"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "VERDICT: BUY" in out and "Nothing was sent" in out
    assert FakeWebull.sent == []


def test_live_needs_exact_confirmation_and_is_idempotent(env, capsys):
    env.setenv(LIVE_ENV, LIVE_ENV_VALUE)
    env.setattr("builtins.input", lambda p="": "yes")
    cli.main(["trade", "TEST", "--halt", "trading", "--filings", "clear"])
    assert FakeWebull.sent == [] and "Cancelled" in capsys.readouterr().out
    env.setattr("builtins.input", lambda p="": "YES TEST 250")
    cli.main(["trade", "TEST", "--halt", "trading", "--filings", "clear"])
    assert len(FakeWebull.sent) == 1
    cli.main(["trade", "TEST", "--halt", "trading", "--filings", "clear"])
    assert len(FakeWebull.sent) == 1
    assert "already sent" in capsys.readouterr().out


def test_unknown_halt_blocks(env, capsys):
    env.setenv(LIVE_ENV, LIVE_ENV_VALUE)
    env.setattr("builtins.input", lambda p="": "YES TEST 250")
    cli.main(["trade", "TEST", "--filings", "clear"])
    assert FakeWebull.sent == [] and "VERDICT: WAIT" in capsys.readouterr().out
