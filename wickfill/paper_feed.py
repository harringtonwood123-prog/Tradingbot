"""Live input feed for the paper worker: writes the point-in-time snapshot it reads.

    python -m wickfill.paper_feed --every-seconds 15

Sources, each labelled in the snapshot:
- candidates: tickers YOU enrolled from your Webull scanner, with the price, % change
  and volume you read off Webull (dashboard Live tab). Nothing else is tagged Webull.
- bars: Alpaca 15-minute bars; each version keeps the time this feed first saw it.
- quote: Alpaca latest quote. Share units are only claimed where Alpaca documents
  them (consolidated SIP sizes are in shares since 2025-11-03). The free IEX feed's
  unit is not documented, so it is written as "unknown" and the worker rejects it.
- status: halts from Nasdaq Trader's official trade-halt RSS; filings from SEC EDGAR.
  If either check fails, the value is "unknown" (fails closed).

Read-only: no orders. The snapshot is replaced atomically.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET_XML
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import UTC, Bar
from .sessions import BAR, ET, new_bar_closed

HALTS_URL = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
NDAQ = "{http://www.nasdaqtrader.com/}"
EXCHANGE_NAMES = {"NASDAQ": "NASDAQ", "NYSE": "NYSE", "ARCA": "NYSE ARCA", "AMEX": "NYSE AMERICAN",
                  "BATS": "CBOE BZX", "IEX": "IEX"}  # OTC and anything else is left out on purpose
FEED_DIR = Path("data/paper-feed")
CANDIDATES = FEED_DIR / "candidates.json"


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat()


def parse_halts(xml_text: str, today: date) -> dict[str, str]:
    """{symbol: 'halted'} for today's halts that have no resumption trade time yet."""
    out: dict[str, str] = {}
    root = ET_XML.fromstring(xml_text.lstrip("\ufeff"))
    for item in root.iter("item"):
        sym = (item.findtext(f"{NDAQ}IssueSymbol") or "").strip().upper()
        day = (item.findtext(f"{NDAQ}HaltDate") or "").strip()
        resumed = (item.findtext(f"{NDAQ}ResumptionTradeTime") or "").strip()
        try:
            halt_day = datetime.strptime(day, "%m/%d/%Y").date()
        except ValueError:
            continue
        if sym and halt_day == today and not resumed:
            out[sym] = "halted"
    return out


def fetch_halts(url: str = HALTS_URL) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "wickfill-paper-feed"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.read(2_000_000).decode("utf-8", "replace")


def load_candidates(path: Path = CANDIDATES) -> list[dict[str, Any]]:
    try:
        rows = json.loads(path.read_text())
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def enroll(symbol: str, price: float, change_pct: float, volume: float, at: datetime,
           session: str | None, path: Path = CANDIDATES) -> None:
    """Record a ticker you took from your Webull scanner, with the numbers Webull showed."""
    rows = [r for r in load_candidates(path) if r.get("symbol") != symbol]
    rows.append({"symbol": symbol, "price": price, "change": change_pct / 100, "volume": volume,
                 "entered_at": _iso(at), "session": session or "closed"})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=1))
    os.replace(tmp, path)


class Feed:
    def __init__(self, alpaca: Any, calendar: Any, edgar: Any = None, halts: Any = fetch_halts,
                 iex_size_unit: str = "unknown", clock: Any = None, bars_seconds: int = 60) -> None:
        self.alpaca, self.calendar, self.edgar, self.halts = alpaca, calendar, edgar, halts
        self.iex_size_unit = iex_size_unit
        self.clock = clock or (lambda: datetime.now(UTC))
        self.bars_seconds = bars_seconds
        self._seen: dict[str, dict[datetime, tuple[str, tuple]]] = {}  # symbol -> start -> (first seen, ohlcv)
        self._bars_at: dict[str, datetime] = {}
        self._exchange: dict[tuple[str, date], str | None] = {}
        self._filings: dict[tuple[str, date], str] = {}

    def _exchange_of(self, symbol: str, today: date) -> str | None:
        key = (symbol, today)
        if key not in self._exchange:
            try:
                a = self.alpaca.asset(symbol)
                self._exchange[key] = EXCHANGE_NAMES.get(str(a.get("exchange", "")).upper())
            except Exception:
                return None  # retry next cycle
        return self._exchange[key]

    def _filings_of(self, symbol: str, today: date) -> str:
        from .checkrun import classify_filings

        key = (symbol, today)
        if key not in self._filings:
            if self.edgar is None:
                return "unknown"
            try:
                hit = self.edgar.lookup(symbol)
                self._filings[key] = classify_filings(self.edgar.submissions(hit[0]), today, 30)[0] if hit else "unknown"
            except Exception:
                return "unknown"
        return self._filings[key]

    def _bars(self, symbol: str, start: datetime, now: datetime) -> list[dict[str, Any]]:
        seen = self._seen.setdefault(symbol, {})
        last = self._bars_at.get(symbol)
        if last is None or (now - last).total_seconds() >= self.bars_seconds or new_bar_closed(last, now):
            for b in self.alpaca.bars(symbol, "15Min", start, now):
                if b.ts + BAR > now:
                    continue  # still forming
                key = (b.open, b.high, b.low, b.close, b.volume)
                if b.ts not in seen or seen[b.ts][1] != key:
                    seen[b.ts] = (_iso(now), key)  # a new or revised version, first seen now
            self._bars_at[symbol] = now
        return [{"symbol": symbol, "start": _iso(ts), "observed_at": first, "open": k[0], "high": k[1],
                 "low": k[2], "close": k[3], "volume": k[4]} for ts, (first, k) in sorted(seen.items()) if ts >= start]

    def _quote(self, symbol: str, now: datetime) -> dict[str, Any] | None:
        try:
            q = self.alpaca.latest_quote(symbol)
        except Exception:
            return None
        if q.get("ts") is None:
            return None
        feed = self.alpaca.feed
        unit = "shares" if feed == "sip" else self.iex_size_unit
        return {"symbol": symbol, "event_at": _iso(q["ts"]), "observed_at": _iso(now), "bid": q.get("bid"),
                "ask": q.get("ask"), "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size"),
                "size_unit": unit, "venue": f"Alpaca {feed.upper()}", "source": f"alpaca-{feed}", "feed": feed}

    def snapshot(self, candidates: list[dict[str, Any]]) -> dict[str, Any]:
        now = self.clock()
        today = now.astimezone(ET).date()
        td = self.calendar.get(today)
        prev = self.calendar.previous(today)
        out: dict[str, Any] = {"published_at": _iso(now), "candidates": [], "market": {},
                               "sources": {"candidates": "your Webull scanner (entered by you)",
                                           "bars": f"Alpaca 15Min {self.alpaca.feed}", "halts": HALTS_URL,
                                           "filings": "SEC EDGAR" if self.edgar else "not checked"}}
        if td is None:
            return out
        halt_at = now
        try:
            halted = parse_halts(self.halts(), today)
            halt_ok = True
        except Exception:
            halted, halt_ok = {}, False
        start = prev.reg_open if prev else td.pre_open
        for c in candidates:
            sym = str(c.get("symbol", "")).upper()
            try:
                entered = datetime.fromisoformat(c["entered_at"])
            except (KeyError, ValueError):
                continue
            if entered.astimezone(ET).date() != today:
                continue  # yesterday's scanner numbers are not today's
            exch = self._exchange_of(sym, today)
            out["candidates"].append({"symbol": sym, "source": "Webull", "exchange": exch or "UNVERIFIED",
                                      "market": "US", "session": c.get("session"), "price": c.get("price"),
                                      "change": c.get("change"), "volume": c.get("volume"),
                                      "event_at": c["entered_at"], "observed_at": c["entered_at"]})
            try:
                bars = self._bars(sym, start, now)
            except Exception:
                bars = []
            out["market"][sym] = {
                "bars": bars, "bars_source": f"alpaca-{self.alpaca.feed}-15Min",
                "quote": self._quote(sym, now),
                "status": {"symbol": sym, "event_at": _iso(halt_at), "observed_at": _iso(now),
                           "halt": halted.get(sym, "trading") if halt_ok else "unknown",
                           "filings": self._filings_of(sym, today), "source": "Nasdaq Trader halts RSS + SEC EDGAR"},
            }
        return out


def publish(snapshot: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(snapshot, allow_nan=False))
    os.replace(tmp, path)  # atomic: the worker never reads a half-written file


def main(argv: list[str] | None = None) -> int:
    from .cli import load_env
    from .cli_check import _alpaca, _calendar, _cfg
    from .providers.edgar import Edgar

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=FEED_DIR / "current.json")
    ap.add_argument("--every-seconds", type=int, default=15)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--probe", nargs="+", metavar="TICKER", help="print raw latest-quote sizes and exit")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    if args.every_seconds < 10:
        ap.error("interval must be at least 10 seconds")
    load_env()
    cfg = _cfg(args)
    try:
        alpaca = _alpaca(cfg)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.probe:
        print(f"Raw latest quotes on the {alpaca.feed.upper()} feed. Under ~$250 a size in shares usually looks like "
              "100, 200, 300; in 100-share lots it looks like 1, 2, 3.")
        for sym in args.probe:
            try:
                q = alpaca.latest_quote(sym.upper())
                print(f"  {sym.upper():<6} bid {q['bid']} x {q['bid_size']}   ask {q['ask']} x {q['ask_size']}   at {q['ts']}")
            except Exception as exc:
                print(f"  {sym.upper():<6} failed: {exc}")
        return 0
    try:
        edgar = Edgar(os.environ.get("SEC_USER_AGENT", ""))
    except ValueError:
        edgar = None
        print("note: SEC_USER_AGENT not set, so filings stay 'unknown' and nothing can enter", file=sys.stderr)
    os.umask(0o077)
    cal_day, feed = None, None
    print(f"paper feed writing {args.out} every {args.every_seconds}s (Ctrl+C to stop). Read-only: no orders.")
    while True:
        now = datetime.now(UTC)
        if cal_day != now.astimezone(ET).date():
            calendar, label = _calendar(alpaca, now)
            if not calendar.verified:
                print(f"warning: {label}; the worker will refuse to trade without a verified calendar", file=sys.stderr)
            feed = Feed(alpaca, calendar, edgar, iex_size_unit=cfg.data.iex_quote_size_unit)
            cal_day = now.astimezone(ET).date()
        try:
            snap = feed.snapshot(load_candidates())
            publish(snap, args.out)
            print(f"{now.astimezone(ET):%H:%M:%S} ET  {len(snap['candidates'])} enrolled tickers")
        except Exception as exc:
            print(f"feed error ({type(exc).__name__}): {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(args.every_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
