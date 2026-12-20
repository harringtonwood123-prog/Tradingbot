"""Trading days, session windows and closed-bar selection (15-minute tape).

Premarket, regular and after-hours bars are kept as separate tapes. Holidays
and early closes come from an exchange calendar when one is available; the
weekday fallback is labelled unverified.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from zoneinfo import ZoneInfo

from .models import UTC, Bar

ET = ZoneInfo("America/New_York")
BAR = timedelta(minutes=15)


@dataclass(frozen=True)
class TradingDay:
    day: date
    pre_open: datetime  # UTC
    reg_open: datetime
    reg_close: datetime
    post_close: datetime
    verified: bool  # True = from an exchange calendar, False = weekday guess

    def session_window(self, session: str) -> tuple[datetime, datetime]:
        if session == "premarket":
            return self.pre_open, self.reg_open
        if session == "regular":
            return self.reg_open, self.reg_close
        if session == "afterhours":
            return self.reg_close, self.post_close
        raise ValueError(f"unknown session {session}")


def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, ET).astimezone(UTC)


def make_day(d: date, open_t: time = time(9, 30), close_t: time = time(16, 0), verified: bool = True) -> TradingDay:
    return TradingDay(d, _at(d, time(4, 0)), _at(d, open_t), _at(d, close_t), _at(d, time(20, 0)), verified)


class Calendar:
    """Maps a date to its TradingDay. Built from Alpaca's /v2/calendar rows, or
    from weekdays only (holidays and early closes unknown) as a fallback."""

    def __init__(self, days: dict[date, TradingDay] | None = None) -> None:
        self._days = days
        self.verified = days is not None

    @classmethod
    def from_alpaca(cls, rows: list[dict[str, Any]]) -> "Calendar":
        days: dict[date, TradingDay] = {}
        for r in rows:
            d = date.fromisoformat(r["date"])
            o = time.fromisoformat(r["open"])
            c = time.fromisoformat(r["close"])
            days[d] = make_day(d, o, c, True)
        return cls(days)

    def get(self, d: date) -> TradingDay | None:
        if self._days is not None:
            return self._days.get(d)
        return make_day(d, verified=False) if d.weekday() < 5 else None

    def previous(self, d: date) -> TradingDay | None:
        for i in range(1, 15):
            td = self.get(d - timedelta(days=i))
            if td is not None:
                return td
        return None


def closed(bars: list[Bar], as_of: datetime) -> list[Bar]:
    """Only bars that had fully closed at `as_of` (drops the forming bar)."""
    return [b for b in bars if b.ts + BAR <= as_of]


def in_window(bars: list[Bar], start: datetime, end: datetime) -> list[Bar]:
    """Bars that start at or after `start` and end at or before `end`."""
    return [b for b in bars if b.ts >= start and b.ts + BAR <= end]


def session_of(ts: datetime, td: TradingDay) -> str | None:
    for name in ("premarket", "regular", "afterhours"):
        s, e = td.session_window(name)
        if s <= ts < e:
            return name
    return None


def prior_regular_close(bars: list[Bar], prev: TradingDay | None) -> tuple[float, datetime] | None:
    """Close of the last regular-session bar of the previous trading day."""
    if prev is None:
        return None
    reg = in_window(bars, prev.reg_open, prev.reg_close)
    if not reg:
        return None
    return reg[-1].close, reg[-1].ts


def new_bar_closed(since: datetime, now: datetime) -> bool:
    """True when a 15-minute boundary lies in (since, now]: a new candle has closed."""
    step = int(BAR.total_seconds())
    return int(now.timestamp()) // step > int(since.timestamp()) // step
