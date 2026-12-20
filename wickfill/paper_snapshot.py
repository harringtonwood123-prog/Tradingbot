"""Point-in-time bridge for the frozen wick-fill rule. No broker operations."""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from .models import UTC, Bar
from .sessions import BAR, ET, Calendar, in_window, session_of
from .setup15 import ARMS, CheckConfig, Flags, Quote, evaluate

RULE = 'forward-2r-v1'
SYMBOL = re.compile(r'[A-Z][A-Z0-9.\-]{0,9}\Z')
EXCHANGES = {'NASDAQ', 'NYSE', 'NYSE ARCA', 'NYSE AMERICAN', 'CBOE BZX', 'IEX'}


def ts(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('timestamp must include offset')
    return result.astimezone(UTC)


def public_id(*parts: object) -> str:
    return uuid5(NAMESPACE_URL, '|'.join(map(str, parts))).hex


def ordered(item: dict, decision: datetime, event: str = 'event_at') -> tuple[datetime, datetime]:
    a, b = ts(item[event]), ts(item['observed_at'])
    if not a <= b <= decision:
        raise ValueError('missing or inconsistent event, observation or decision timestamp')
    return a, b


def positive_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _versions(rows: list[dict], symbol: str, at: datetime) -> tuple[list[Bar], dict[datetime, datetime]]:
    versions: dict[datetime, tuple[datetime, Bar]] = {}
    for r in rows:
        if r.get('symbol') != symbol:
            raise ValueError('bar symbol mismatch')
        start, known = ts(r['start']), ts(r['observed_at'])
        if not start + BAR <= known <= at:
            continue  # future, unknown-at-decision, or not closed when captured
        if start.minute % 15 or start.second or start.microsecond:
            raise ValueError('bar is not a 15-minute boundary')
        o, h, l, c = (r[k] for k in ('open', 'high', 'low', 'close'))
        v = r['volume']
        if not all(positive_number(x) for x in (o, h, l, c)) or not l <= min(o, c) <= max(o, c) <= h \
                or type(v) not in (int, float) or not math.isfinite(v) or v < 0:
            raise ValueError('invalid OHLCV')
        bar = Bar(start, o, h, l, c, v)
        before = versions.get(start)
        if before and known == before[0] and bar != before[1]:
            raise ValueError('conflicting same-time bar versions')
        if before is None or known > before[0]:
            versions[start] = known, bar
    return [versions[k][1] for k in sorted(versions)], {k: v[0] for k, v in versions.items()}


def pool(rows: list[dict], at: datetime, session: str) -> tuple[list[dict], list[tuple[dict, str]]]:
    regular, secondary, rejected = [], [], []
    for r in rows:
        try:
            event, _ = ordered(r, at)
            if not SYMBOL.fullmatch(r['symbol']) or r['exchange'] not in EXCHANGES or r['market'] != 'US':
                raise ValueError('unverified US listing or symbol')
            if not all(positive_number(r[x]) for x in ('price', 'change', 'volume')):
                raise ValueError('unusable screener metrics')
            p, c, v = r['price'], r['change'], r['volume']
            if r['source'] == 'Webull' and session == 'regular' and event.astimezone(ET).date() == at.astimezone(ET).date() \
                    and r['session'] == session and .2 <= p <= 30 and c >= .15 and v > 2_000_000:
                regular.append(r)
            elif r['source'] == 'Yahoo' and r.get('print_valid') is True and r['session'] == session \
                    and event.astimezone(ET).date() == at.astimezone(ET).date() \
                    and .1 <= p <= 50 and c > .1 and v > 300_000:
                secondary.append(r)
            else:
                raise ValueError('unverified session or outside the frozen candidate pool')
        except (KeyError, TypeError, ValueError) as ex:
            rejected.append((r, str(ex)))
    def ranked_distinct(rows):
        return sorted({r['symbol']: r for r in sorted(rows, key=lambda x: (ts(x['observed_at']), x['symbol']))}.values(),
                      key=lambda r: (-r['change'], r['symbol']))
    regular, secondary = ranked_distinct(regular), ranked_distinct(secondary)
    gain = {r['symbol']: i for i, r in enumerate(secondary)}
    dollars = {r['symbol']: i for i, r in enumerate(sorted(secondary, key=lambda r: (-r['volume'] * r['price'], r['symbol'])))}
    secondary.sort(key=lambda r: (gain[r['symbol']] + dollars[r['symbol']], r['symbol']))
    primary = regular[:15]
    seen = {r['symbol'] for r in primary}
    return primary + [r for r in secondary[:15] if r['symbol'] not in seen], rejected


def admissible_quote(raw: dict, symbol: str, at: datetime, established: datetime) -> Quote:
    event, captured = ordered(raw, at)
    if raw['symbol'] != symbol or raw['size_unit'] != 'shares' or not raw.get('venue') or not raw.get('source'):
        raise ValueError('quote identity, venue, source, or share units missing')
    if event < established or (at - captured).total_seconds() > CheckConfig().quote_max_age_seconds:
        raise ValueError('quote predates signal or capture is stale')
    if not all(positive_number(raw.get(k)) for k in ('bid', 'ask', 'bid_size', 'ask_size')) \
            or raw['bid'] > raw['ask'] or any(raw[k] % 1 for k in ('bid_size', 'ask_size')):
        raise ValueError('unusable quote prices or share size')
    return Quote(raw['bid'], raw['ask'], raw['bid_size'], raw['ask_size'], event, raw['venue'], raw['source'])


def assess(row: dict, market: dict, at: datetime, calendar: Calendar):
    symbol = row['symbol']
    day = calendar.get(at.astimezone(ET).date())
    if day is None or not day.verified:
        raise ValueError('exchange calendar did not confirm a trading day')
    session = session_of(at, day)
    if session is None:
        raise ValueError('outside the configured US equity sessions')
    if not market.get('bars_source'):
        raise ValueError('chart source missing')
    bars, known = _versions(market['bars'], symbol, at)
    start, end = day.session_window(session)
    today = in_window(bars, start, end)
    prev = calendar.previous(day.day)
    # The last available bar is not necessarily the official close.
    prior = next((b.close for b in bars if prev and b.ts + BAR == prev.reg_close), None)
    flag = market.get('status', {})
    halt = filings = 'unknown'
    catalyst = 'UNVERIFIED'
    try:
        flag_at, _ = ordered(flag, at)
        if flag['symbol'] == symbol and flag.get('source') and flag_at >= start \
                and at - flag_at <= timedelta(seconds=120):
            halt = flag.get('halt', 'unknown')
            filings = flag.get('filings', 'unknown')
            catalyst = flag.get('catalyst', 'UNVERIFIED')
    except (KeyError, TypeError, ValueError):
        pass
    flag_value = Flags(halt, filings, catalyst=catalyst)
    why = []
    quote = None
    quote_raw = market.get('quote') or {}
    if today:
        try:
            quote = admissible_quote(quote_raw, symbol, at, max(known[b.ts] for b in today))
        except (KeyError, TypeError, ValueError) as ex:
            why.append(str(ex) if not isinstance(ex, KeyError) else 'timestamped quote and displayed size missing')
    else:
        why.append('no verified closed bar in this session')
    ev = evaluate(symbol, session, at, today, end, prior, quote, flag_value, CheckConfig())
    cutoff = day.post_close if session == 'afterhours' else day.reg_close
    return ev, bars, cutoff, why, known


def comparison(row: dict, market: dict, at: datetime, ev, why: list[str], known: dict,
               run_mode: str, recheck: bool = False) -> dict:
    q, raw = ev.quote, market.get('quote') or {}
    d = ev.arms['baseline']
    bar_end = ev.last_bar.ts + BAR if ev.last_bar else None
    capture = ts(raw['observed_at']) if q else None
    opportunity = public_id(RULE, ev.symbol, ev.session, ev.wick.ts) if ev.wick else None
    return {
        'kind': 'candidate_quote_recheck' if recheck else 'candidate_quote', 'opportunity_id': opportunity,
        'event_id': public_id(RULE, run_mode, ev.symbol, ev.session, at), 'rule_version': RULE,
        'mode': run_mode, 'symbol': ev.symbol, 'session': ev.session, 'candidate_source': row['source'],
        'source': market['bars_source'], 'observed_at': at, 'recorded_at': datetime.now(UTC), 'decision_at': at,
        'wick_start': ev.wick.ts if ev.wick else None, 'last_closed_bar_start': ev.last_bar.ts if ev.last_bar else None,
        'signal_closed_at': bar_end, 'signal_data_observed_at': known.get(ev.last_bar.ts) if ev.last_bar else None,
        'trigger': ev.trigger, 'target': ev.target, 'stop': ev.stop, 'signal_close': ev.chart_close,
        'signal_rr': ev.chart_rr, 'quote_source': q.source if q else None, 'venue': q.venue if q else None,
        'quote_feed': raw.get('feed') if q else None, 'quote_viewer_updated_at': q.ts if q else None,
        'quote_captured_at': capture, 'signal_to_quote_s': (capture - bar_end).total_seconds() if capture and bar_end else None,
        'bid': q.bid if q else None, 'ask': q.ask if q else None, 'bid_size': q.bid_size if q else None,
        'ask_size': q.ask_size if q else None, 'size': d.shares or None, 'sizing_rule': d.binding_cap or None,
        'notional': d.entry * d.shares if d.entered else None,
        'gross_stop_risk': (d.entry - ev.stop) * d.shares if d.entered else None,
        'quote_rr': d.rr, 'quote_progress': d.progress,
        'spread_pct_mid': 200*(q.ask-q.bid)/(q.ask+q.bid) if q else None,
        **{key: ev.arms[arm].state for key, arm in zip(('baseline','two_r','partial'), ARMS)},
        'arm_reasons': {arm: dec.reasons for arm, dec in ev.arms.items()}, 'state': ev.state,
        'reason': ev.reasons + why, 'exit_status': None, 'fee_estimate': None, 'complete_trade': False,
        'verified_broker_paper_fill': False, 'evidence': {'candidate': row, 'status': market.get('status'),
        'quote': raw if q else None, 'chart_prefix': [b for b in market['bars'] if
        ts(b['start']) + BAR <= ts(b['observed_at']) <= at]},
    }
