"""Live watchlist for the dashboard: rechecks your tickers while the page is open.

Read-only. Quotes refresh every `quote_seconds`; 15m bars at most every
`bars_seconds` (a new candle only closes every 15 minutes). The ledger gets a
row only when a ticker's state changes, and open modeled paper positions are
graded against the live quote. Nothing is sent to a broker, Discord or phone.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Config
from .models import UTC, Bar
from .sessions import ET, new_bar_closed
from .setup15 import Flags, Quote


class CachedData:
    """Wraps the Alpaca data client so repeated polls reuse 15m bars."""

    def __init__(self, inner: Any, bars_seconds: int, clock: Any) -> None:
        self.inner = inner
        self.feed = inner.feed
        self.bars_seconds = bars_seconds
        self.clock = clock
        self._bars: dict[str, tuple[datetime, datetime, list[Bar]]] = {}

    def bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> list[Bar]:
        hit = self._bars.get(symbol)
        now = self.clock()
        if hit and hit[1] <= start and (now - hit[0]).total_seconds() < self.bars_seconds \
                and not new_bar_closed(hit[0], now):
            return [b for b in hit[2] if start <= b.ts < end]
        rows = self.inner.bars(symbol, timeframe, start, end)
        self._bars[symbol] = (now, start, rows)
        return rows

    def __getattr__(self, name: str) -> Any:  # news, latest_quote, calendar
        return getattr(self.inner, name)


@dataclass
class Row:
    symbol: str
    halt: str = "unknown"
    halt_day: date | None = None
    manual_quote: Quote | None = None
    filings: tuple[date, Flags, list[str]] | None = None
    state: str = ""
    verdict: str = ""
    why: str = ""
    changed_at: datetime | None = None
    updated_at: datetime | None = None
    ev: Any = None
    ctx: Any = None
    quote_note: str = ""
    error: str = ""
    label: str = ""
    exit_notes: list[str] = field(default_factory=list)


class LiveWatch:
    def __init__(self, cfg: Config, alpaca_factory: Any, path: str | Path = "data/watchlist.json",
                 clock: Any = None, quote_seconds: int = 15, bars_seconds: int = 60) -> None:
        self.cfg = cfg
        self.path = Path(path)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.quote_seconds = quote_seconds
        self.bars_seconds = bars_seconds
        self._factory = alpaca_factory
        self._data: CachedData | None = None
        self._calendar: tuple[date, Any, str] | None = None
        self.last_refresh: datetime | None = None
        self.error = ""
        self.rows: dict[str, Row] = {}
        try:
            for s in json.loads(self.path.read_text()):
                self.rows[str(s)] = Row(str(s))
        except (OSError, ValueError):
            pass

    # ---- watchlist edits -----------------------------------------------------

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(list(self.rows)))

    def add(self, symbols: list[str]) -> None:
        for s in symbols:
            self.rows.setdefault(s, Row(s))
        self._save()
        self.last_refresh = None

    def remove(self, symbol: str) -> None:
        self.rows.pop(symbol, None)
        self._save()

    def set_halt(self, symbol: str, value: str) -> None:
        r = self.rows.get(symbol)
        if r and value in ("trading", "halted", "unknown"):
            r.halt, r.halt_day = value, self.clock().astimezone(ET).date()
            self.last_refresh = None

    def set_quote(self, symbol: str, quote: Quote) -> None:
        r = self.rows.get(symbol)
        if r:
            r.manual_quote = quote
            self.last_refresh = None

    # ---- refresh ---------------------------------------------------------------

    def data(self) -> CachedData:
        if self._data is None:
            self._data = CachedData(self._factory(self.cfg), self.bars_seconds, self.clock)
        return self._data

    def calendar(self, now: datetime) -> tuple[Any, str]:
        from .cli_check import _calendar

        today = now.astimezone(ET).date()
        if self._calendar is None or self._calendar[0] != today:
            cal, label = _calendar(self.data(), now)
            self._calendar = (today, cal, label)
        return self._calendar[1], self._calendar[2]

    def _quote(self, r: Row, now: datetime) -> Quote | None:
        q = r.manual_quote
        if q is not None and q.ts is not None and (now - q.ts).total_seconds() <= self.cfg.check.quote_max_age_seconds:
            r.quote_note = "your pasted quote"
            return q
        r.manual_quote = None
        try:
            d = self.data().latest_quote(r.symbol)
            r.quote_note = (f"Alpaca {self.data().feed.upper()} quote: one data source, not necessarily the best "
                            "bid/offer across exchanges")
            return Quote(d["bid"], d["ask"], d["bid_size"], d["ask_size"], d["ts"], d["venue"],
                         f"alpaca-{self.data().feed}")
        except Exception as exc:
            r.quote_note = f"quote unavailable ({type(exc).__name__})"
            return None

    def _flags(self, r: Row, now: datetime) -> tuple[Flags, list[str]]:
        from .checkrun import auto_flags
        from .providers.edgar import Edgar
        import os

        today = now.astimezone(ET).date()
        if r.halt_day != today:
            r.halt, r.halt_day = "unknown", today  # a halt confirmation only counts for the day it was given
        if r.filings is None or r.filings[0] != today:
            edgar = None
            try:
                edgar = Edgar(os.environ.get("SEC_USER_AGENT", ""))
            except ValueError:
                pass
            flags, notes = auto_flags(r.symbol, edgar, self.data(), now.date(), self.cfg.check, "unknown")
            r.filings = (today, flags, notes)
        base = r.filings[1]
        return Flags(halt=r.halt, filings=base.filings, filings_detail=base.filings_detail), r.filings[2]

    def refresh(self, force: bool = False) -> None:
        from .checkrun import run_check
        from .exits import evaluate_exit
        from .ledger import Ledger
        from .trading import verdict

        now = self.clock()
        if not force and self.last_refresh and (now - self.last_refresh).total_seconds() < self.quote_seconds:
            return
        self.last_refresh = now
        try:
            calendar, cal_label = self.calendar(now)
        except Exception as exc:
            self.error = f"market data unavailable: {exc}"
            return
        self.error = ""
        delay = self.cfg.data.check_bars_delay_minutes
        label = (f"Alpaca 15m bars, {self.data().feed.upper()} feed" + (f", {delay} min delayed" if delay else "")
                 + f"; {cal_label}")
        ledger = Ledger(self.cfg.ledger_path)
        try:
            for r in self.rows.values():
                try:
                    quote = self._quote(r, now)
                    flags, notes = self._flags(r, now)
                    ev, ctx = run_check(r.symbol, now, self.data(), calendar, quote, flags, self.cfg.check, None, delay)
                except Exception as exc:
                    r.error, r.updated_at = f"{type(exc).__name__}: {str(exc)[:160]}", now
                    continue
                ctx.notes += notes + ([r.quote_note] if r.quote_note else [])
                v, why = verdict(ev, self.cfg.check)
                if ev.state != r.state:
                    if r.state:
                        r.changed_at = now
                    if ctx.day is not None and ctx.cutoff is not None:
                        ledger.record_check(ev, now, "prospective", "live watch", label, ctx.day.day.isoformat(),
                                            ctx.cutoff)
                r.state, r.verdict, r.why, r.ev, r.ctx, r.error, r.updated_at = ev.state, v, why, ev, ctx, "", now
                r.label = label
                r.exit_notes = []
                if quote is not None:
                    for pos in ledger.open_positions(r.symbol):
                        res = evaluate_exit(pos, ctx.bars, quote, now, self.cfg.check)
                        if res.legs or res.position.status != pos.status or res.position.last_bar_end != pos.last_bar_end:
                            ledger.save_exit(res.position, res.legs)
                        for leg in res.legs:
                            r.exit_notes.append(f"paper {pos.arm}: {leg.kind} "
                                                + (f"{leg.filled} sh at {leg.price}" if leg.supported else "UNSUPPORTED")
                                                + f" - {leg.reason}")
        finally:
            ledger.close()
