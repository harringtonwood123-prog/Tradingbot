"""SQLite paper ledger. Insert-only for observations, quotes and exit legs, so
evidence is never overwritten. Nothing here places or routes an order."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .exits import Leg, Position
from .models import UTC
from .setup15 import ARMS, Evaluation

_SCHEMA = """
CREATE TABLE IF NOT EXISTS setups (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE, symbol TEXT, trade_date TEXT, session TEXT,
  wick_ts TEXT, trigger REAL, target REAL, first_seen TEXT, first_state TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY, setup_id INTEGER, symbol TEXT, observed_at TEXT, as_of TEXT, mode TEXT,
  screen_source TEXT, data_source TEXT, session TEXT, state TEXT, reasons TEXT,
  wick_ts TEXT, reclaim_ts TEXT, trigger REAL, stop REAL, target REAL, chart_close REAL,
  chart_rr REAL, chart_progress REAL, verified_change REAL, prior_close REAL,
  bid REAL, ask REAL, bid_size REAL, ask_size REAL, quote_ts TEXT, quote_age_s REAL,
  quote_venue TEXT, quote_source TEXT, halt TEXT, filings TEXT, catalyst TEXT, arms TEXT);
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY, setup_id INTEGER, arm TEXT, symbol TEXT, mode TEXT, entry_ts TEXT,
  entry REAL, shares INTEGER, remaining INTEGER, stop REAL, initial_stop REAL, target REAL,
  cutoff TEXT, status TEXT, partial_done INTEGER, last_bar_end TEXT, unsupported_reason TEXT,
  binding_cap TEXT, session TEXT, UNIQUE(setup_id, arm));
CREATE TABLE IF NOT EXISTS legs (
  id INTEGER PRIMARY KEY, position_id INTEGER, kind TEXT, intended REAL, requested INTEGER,
  filled INTEGER, price REAL, supported INTEGER, reason TEXT, tape_time TEXT, quote_ts TEXT,
  bid REAL, ask REAL, bid_size REAL, venue TEXT, observed_at TEXT);
CREATE TABLE IF NOT EXISTS arm_decisions (
  setup_id INTEGER, arm TEXT, first_at TEXT, state TEXT, reasons TEXT, PRIMARY KEY(setup_id, arm));
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, setup_key TEXT, mode TEXT, symbol TEXT, trade_date TEXT, sent_at TEXT, shares INTEGER,
  entry REAL, take_profit REAL, stop REAL, risk REAL, client_ids TEXT, status TEXT, response TEXT,
  UNIQUE(setup_key, mode));
CREATE TABLE IF NOT EXISTS watch (
  setup_id INTEGER PRIMARY KEY, outcome TEXT, r REAL, at TEXT, graded_at TEXT);
"""


def _iso(ts: datetime | None) -> str | None:
    return ts.astimezone(UTC).isoformat() if ts else None


def _dt(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


class Ledger:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---- entries ---------------------------------------------------------

    def record_check(self, ev: Evaluation, observed_at: datetime, mode: str, screen_source: str,
                     data_source: str, trade_date: str, cutoff: datetime) -> tuple[int | None, bool, list[str]]:
        """Store one check. Returns (setup id, whether the setup is new, notes)."""
        notes: list[str] = []
        setup_id: int | None = None
        is_new = False
        if ev.wick is not None:
            key = f"{ev.symbol}|{trade_date}|{ev.session}|{_iso(ev.wick.ts)}"
            row = self.db.execute("SELECT id FROM setups WHERE key=?", (key,)).fetchone()
            if row is None:
                cur = self.db.execute(
                    "INSERT INTO setups(key,symbol,trade_date,session,wick_ts,trigger,target,first_seen,first_state,mode)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (key, ev.symbol, trade_date, ev.session, _iso(ev.wick.ts), ev.trigger, ev.target,
                     _iso(observed_at), ev.state, mode))
                setup_id, is_new = cur.lastrowid, True
            else:
                setup_id = row["id"]
                notes.append("recheck of a wick already in the ledger (not a new independent setup)")
        q = ev.quote
        self.db.execute(
            "INSERT INTO observations(setup_id,symbol,observed_at,as_of,mode,screen_source,data_source,session,state,"
            "reasons,wick_ts,reclaim_ts,trigger,stop,target,chart_close,chart_rr,chart_progress,verified_change,"
            "prior_close,bid,ask,bid_size,ask_size,quote_ts,quote_age_s,quote_venue,quote_source,halt,filings,"
            "catalyst,arms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (setup_id, ev.symbol, _iso(observed_at), _iso(ev.as_of), mode, screen_source, data_source, ev.session,
             ev.state, json.dumps(ev.reasons), _iso(ev.wick.ts if ev.wick else None),
             _iso(ev.reclaim.ts if ev.reclaim else None), ev.trigger, ev.stop, ev.target, ev.chart_close,
             ev.chart_rr, ev.chart_progress, ev.verified_change, ev.prior_close,
             q.bid if q else None, q.ask if q else None, q.bid_size if q else None, q.ask_size if q else None,
             _iso(q.ts) if q else None, (ev.as_of - q.ts).total_seconds() if q and q.ts else None,
             q.venue if q else None, q.source if q else None, ev.flags.halt, ev.flags.filings, ev.flags.catalyst,
             json.dumps({k: asdict(v) for k, v in ev.arms.items()}, default=str)))
        if setup_id is not None:
            for arm, d in ev.arms.items():
                self.db.execute("INSERT OR IGNORE INTO arm_decisions VALUES(?,?,?,?,?)",
                                (setup_id, arm, _iso(observed_at), d.state, json.dumps(d.reasons)))
                if d.entered and d.entry is not None and ev.stop is not None and ev.target is not None:
                    exists = self.db.execute("SELECT 1 FROM positions WHERE setup_id=? AND arm=?",
                                             (setup_id, arm)).fetchone()
                    if exists:
                        continue
                    self.db.execute(
                        "INSERT INTO positions(setup_id,arm,symbol,mode,entry_ts,entry,shares,remaining,stop,"
                        "initial_stop,target,cutoff,status,partial_done,last_bar_end,unsupported_reason,binding_cap,"
                        "session) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (setup_id, arm, ev.symbol, mode, _iso(observed_at), d.entry, d.shares, d.shares, ev.stop,
                         ev.stop, ev.target, _iso(cutoff), "OPEN", 0, None, "", d.binding_cap, ev.session))
                    notes.append(f"{arm}: provisional paper entry recorded ({d.shares} shares at the ask {d.entry})")
        self.db.commit()
        return setup_id, is_new, notes

    # ---- exits -----------------------------------------------------------

    def open_positions(self, symbol: str | None = None) -> list[Position]:
        sql = "SELECT * FROM positions WHERE status='OPEN'" + (" AND symbol=?" if symbol else "")
        rows = self.db.execute(sql, (symbol,) if symbol else ()).fetchall()
        return [Position(r["id"], r["symbol"], r["arm"], _dt(r["entry_ts"]), r["entry"], r["shares"],  # type: ignore[arg-type]
                         r["remaining"], r["stop"], r["initial_stop"], r["target"], _dt(r["cutoff"]),  # type: ignore[arg-type]
                         r["status"], bool(r["partial_done"]), _dt(r["last_bar_end"]), r["unsupported_reason"])
                for r in rows]

    def save_exit(self, pos: Position, legs: list[Leg]) -> None:
        for leg in legs:
            q = leg.quote
            self.db.execute(
                "INSERT INTO legs(position_id,kind,intended,requested,filled,price,supported,reason,tape_time,"
                "quote_ts,bid,ask,bid_size,venue,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pos.id, leg.kind, leg.intended, leg.requested, leg.filled, leg.price, int(leg.supported), leg.reason,
                 _iso(leg.tape_time), _iso(q.ts) if q else None, q.bid if q else None, q.ask if q else None,
                 q.bid_size if q else None, q.venue if q else None, _iso(leg.observed_at)))
        self.db.execute(
            "UPDATE positions SET remaining=?, stop=?, status=?, partial_done=?, last_bar_end=?, unsupported_reason=?"
            " WHERE id=?", (pos.remaining, pos.stop, pos.status, int(pos.partial_done), _iso(pos.last_bar_end),
                            pos.unsupported_reason, pos.id))
        self.db.commit()

    # ---- watch grading and reads -------------------------------------------

    def save_watch(self, setup_id: int, outcome: str, r: float | None, at: datetime | None, graded_at: datetime) -> None:
        self.db.execute("INSERT OR REPLACE INTO watch VALUES(?,?,?,?,?)",
                        (setup_id, outcome, r, _iso(at), _iso(graded_at)))
        self.db.commit()

    # ---- broker orders (the `trade` command) ---------------------------------

    def order_sent(self, setup_key: str, mode: str) -> bool:
        return bool(self.rows("SELECT 1 FROM orders WHERE setup_key=? AND mode=?", (setup_key, mode)))

    def day_orders(self, trade_date: str, mode: str) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM orders WHERE trade_date=? AND mode=? AND status!='FAILED' ORDER BY id",
                         (trade_date, mode))

    def save_order(self, setup_key: str, mode: str, symbol: str, trade_date: str, sent_at: datetime, shares: int,
                   entry: float, take_profit: float, stop: float, risk: float, ids: dict[str, str], status: str,
                   response: Any) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO orders(setup_key,mode,symbol,trade_date,sent_at,shares,entry,take_profit,stop,risk,"
            "client_ids,status,response) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (setup_key, mode, symbol, trade_date, _iso(sent_at), shares, entry, take_profit, stop, risk,
             json.dumps(ids), status, json.dumps(response, default=str)))
        self.db.commit()

    def rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()


__all__ = ["Ledger", "ARMS"]
