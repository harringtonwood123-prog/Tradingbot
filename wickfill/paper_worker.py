"""Run the frozen comparison from point-in-time snapshots; isolated Alpaca PAPER pilot."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .alpaca_paper import TERMINAL, Paper, PaperApiError, bracket, client_id, receipt
from .exits import evaluate_exit
from .ledger import Ledger
from .models import UTC
from .paper_snapshot import RULE, admissible_quote, assess, comparison, ordered, pool, public_id, ts, _versions
from .sessions import BAR, ET, Calendar, session_of
from .setup15 import CheckConfig


def append(path, event):
    with path.open('a', encoding='utf-8') as out:
        out.write(json.dumps(event, default=lambda x:x.isoformat(), allow_nan=False, separators=(',', ':'))+'\n')
        out.flush()
        os.fsync(out.fileno())


def read_events(path):
    if path.exists():
        with path.open(encoding='utf-8') as src:
            for line in src:
                yield json.loads(line)


def journal(data):
    return Ledger(data / 'comparison.sqlite')


def grade_positions(snapshot, at, led, log):
    for pos in led.open_positions():
        m = snapshot.get('market', {}).get(pos.symbol, {})
        q = None
        bars = []
        try:
            if m.get('bars_source'):
                bars, _ = _versions(m['bars'], pos.symbol, at)
            q = admissible_quote(m['quote'], pos.symbol, at, pos.entry_ts)
            # No unannounced quote feed/venue replacement. Only use a timely trading-state check.
            entry = led.rows('SELECT o.quote_source,o.quote_venue,o.quote_ts FROM observations o JOIN positions p '
                             'ON p.setup_id=o.setup_id AND p.entry_ts=o.observed_at WHERE p.id=?', (pos.id,))[0]
            status = m['status']
            s, _ = ordered(status, at)
            if status.get('symbol') != pos.symbol or status.get('halt') != 'trading' or not status.get('source') \
                    or (at - s).total_seconds() > 120 or q.source != entry['quote_source'] or q.venue != entry['quote_venue'] \
                    or q.ts >= pos.cutoff or q.ts <= pos.entry_ts:
                q = None
        except (IndexError, KeyError, TypeError, ValueError):
            q = None
        previous_rows = [e for e in read_events(log) if e.get('symbol') == pos.symbol and
                         e.get('observed_at') == pos.entry_ts.isoformat() and e.get('quote_captured_at')]
        entry_capture = previous_rows[-1]['quote_captured_at'] if previous_rows else None
        if q:
            append(log, {'kind':'exit_quote_checkpoint','symbol':pos.symbol,'arm':pos.arm,'position_id':pos.id,
                'observed_at':at,'entry_quote_at':entry_capture,'quote_viewer_updated_at':q.ts,
                'quote_captured_at':m['quote']['observed_at'],'venue':q.venue,'bid':q.bid,'ask':q.ask,
                'bid_size':q.bid_size,'ask_size':q.ask_size,'evidence':m['quote']})
        # A 15-minute bar spanning the entry or a prior supported partial cannot order its intrabar prices.
        if pos.partial_done:
            sold = led.rows("SELECT observed_at FROM legs WHERE position_id=? AND kind='PARTIAL' AND supported=1 ORDER BY id DESC LIMIT 1", (pos.id,))
            changed = ts(sold[0]['observed_at']) if sold else at
        else:
            changed = pos.entry_ts
        eligible_bars = [b for b in bars if b.ts >= changed and b.ts + BAR <= pos.cutoff]
        # If the excluded overlapping interval touched a level, do not infer a supported exit from a later quote.
        overlap = [b for b in bars if b.ts < changed < b.ts + BAR <= pos.cutoff and
                   (b.low <= pos.stop or (not pos.partial_done and b.high >= pos.target))]
        if overlap and any(b.ts + BAR > (pos.last_bar_end or changed) for b in overlap):
            append(log, {'kind':'exit_tape_observation','symbol':pos.symbol,'arm':pos.arm,'position_id':pos.id,
                'observed_at':at,'tape_time':overlap[0].ts,'reason':'price path overlaps entry or stop change',
                'status':'unsupported','complete_trade':False})
            pos.status = 'UNSUPPORTED'
            pos.unsupported_reason = 'entry or stop change interval had ambiguous path'
            led.save_exit(pos, [])
            continue
        res = evaluate_exit(pos, eligible_bars, q, at, CheckConfig())
        led.save_exit(res.position, res.legs)
        for leg in res.legs:
            names = {'PARTIAL':'partial_target','CUTOFF':'session_cutoff','STOP':'stop','TARGET':'target'}
            append(log, {'kind':'exit_leg','symbol':pos.symbol,'position_id':pos.id,
                'arm':{'baseline':'baseline','variant_a':'two_r','variant_b':'partial'}[pos.arm],
                'leg':names[leg.kind],'entry_quote_at':entry_capture,'observed_at':at,'trigger':leg.intended,
                'tape_time':leg.tape_time,'requested':leg.requested,'shares':leg.filled,'price':leg.price,
                'quote_viewer_updated_at':leg.quote.ts if leg.quote else None,
                'quote_captured_at':m['quote']['observed_at'] if leg.quote else None,
                'venue':leg.quote.venue if leg.quote else None,'evidence':m['quote'] if leg.quote else None,
                'fees':None,'fee_source':None,'complete_trade':False,'reason':leg.reason,
                'status':'quote_supported_provisional' if leg.supported else 'unsupported'})


def cycle(snapshot, at, calendar, data, mode):
    log = data / 'comparison.jsonl'
    td = calendar.get(at.astimezone(ET).date())
    session = session_of(at, td) if td and td.verified else None
    # Future payloads are never usable; a stale transport cannot produce a new decision.
    published = ts(snapshot['published_at']) if snapshot else None
    if published is None or not timedelta(0) <= at - published <= timedelta(minutes=2):
        snapshot = {}
    led = journal(data)
    picks = []
    try:
        grade_positions(snapshot, at, led, log)
        if not snapshot or not session:
            append(log, {'kind':'worker_skip','observed_at':at,'mode':mode,
                'reason':'fresh input snapshot missing' if not snapshot else 'market session unverified or closed'})
            return []
        ranked, skipped = pool(snapshot['candidates'], at, session)
        for r, reason in skipped:
            append(log, {'kind':'screened_radar','symbol':r.get('symbol'),'candidate_source':r.get('source'),
                'observed_at':at,'session':session,'mode':mode,'reason':reason,'complete_trade':False})
        for r in ranked:
            symbol = r['symbol']
            try:
                m = snapshot['market'][symbol]
                ev, _, cutoff, why, known = assess(r,m,at,calendar)
                # Keep after-hours observations separate from the frozen baseline, which ends at the regular close.
                lane = 'extended_watch_only' if session == 'afterhours' else mode
                if session == 'afterhours':
                    for dec in ev.arms.values():
                        if dec.entered:
                            dec.state = 'WATCH_EXTENDED'
                            dec.reasons.append('frozen experiment ends at the regular cutoff')
                    if ev.state == 'PAPER_ENTRY_PROVISIONAL':
                        ev.state = 'WATCH_EXTENDED'
                _, new, _ = led.record_check(ev, at, lane, r['source'], m['bars_source'], td.day.isoformat(), cutoff)
                event = comparison(r,m,at,ev,why,known,lane,bool(ev.wick and not new))
                append(log, event)
                if ev.arms['baseline'].entered:
                    picks.append((ev,event))
            except (KeyError, TypeError, ValueError) as ex:
                append(log, {'kind':'screened_radar','symbol':symbol,'candidate_source':r['source'],
                    'observed_at':at,'session':session,'mode':mode,'reason':str(ex),'complete_trade':False})
    finally:
        led.close()
    return picks


def pilot(paper, td, at, data, picks):
    """At most one robot-owned opening attempt per regular day. No action on external positions."""
    log = data / 'broker-paper.jsonl'
    rows = list(read_events(log))
    intents = [r for r in rows if r.get('kind') == 'entry_intent']
    is_open = td and td.verified and td.reg_open <= at < td.reg_close
    if not is_open:
        return
    paper.account(require_match=True)
    live_orders = paper.open_orders()
    positions = paper.positions()
    if intents:
        previous = intents[-1]
        cid, symbol = previous['client_order_id'], previous['symbol']
        held = [p for p in positions if p['symbol'] == symbol]
        parent = paper.lookup(cid, nested=True)
        unwind_id = client_id(previous['opportunity_id'], 'cutoff')
        sell_sent = any(r.get('kind') == 'cutoff_intent' and r['client_order_id'] == unwind_id for r in rows)
        unwind = paper.lookup(unwind_id) if sell_sent else None
        if unwind:
            append(log, receipt(unwind))
        if not parent:
            # A missing order after a send/connection error is not authority to retry.
            append(log, {'kind':'operator_check','reason':'previous submission still not found; do not retry',
                         'client_order_id':cid,'observed_at':at})
            return
        append(log, receipt(parent))
        family = {p['id'] for p in [parent, *(parent.get('legs') or []), *([unwind] if unwind else [])]}
        if any(o['id'] not in family for o in live_orders) or len(held) != len(positions):
            append(log, {'kind':'operator_check','reason':'unowned order or position','observed_at':at})
            return
        expired_entry = at > ts(previous['at']) + timedelta(seconds=45)
        if at >= td.reg_close - timedelta(minutes=10) or (previous['date'] != td.day.isoformat()) \
                or ((data/'KILL_SWITCH').exists() and not sell_sent):
            if any(o['client_order_id'] != unwind_id for o in live_orders):
                for o in live_orders:
                    if o['client_order_id'] != unwind_id and o.get('status') != 'pending_cancel':
                        append(log, {'kind':'cancel_intent','order_id':o['id'],'observed_at':at})
                        paper.cancel(o['id'])
                return  # reconcile the cancellation and actual held quantity next cycle
            if held and not sell_sent and at < td.reg_close - timedelta(seconds=30):
                qty, filled = Decimal(held[0]['qty']), Decimal(parent['filled_qty'])
                exits = sum((Decimal(x.get('filled_qty','0') or '0') for x in (parent.get('legs') or [])), Decimal(0))
                if not (qty > 0 and qty == filled - exits and qty == qty.to_integral_value()):
                    raise ValueError('cannot reconcile short, fractional or externally changed position')
                payload = dict(symbol=symbol,qty=str(int(qty)),side='sell',type='market',time_in_force='day',
                               extended_hours=False,client_order_id=unwind_id)
                append(log, {'kind':'cutoff_intent','client_order_id':unwind_id,'observed_at':at,'payload':payload})
                paper.send(payload)
            if held and sell_sent and (not unwind or unwind.get('status') in TERMINAL):
                append(log, {'kind':'operator_check','reason':'cutoff submission resolved ambiguously; check position manually',
                             'client_order_id':unwind_id,'observed_at':at})
            if previous['date'] == td.day.isoformat() or positions or live_orders:
                return
        elif (expired_entry or parent['status'] == 'partially_filled') and parent['status'] not in TERMINAL:
            if parent['status'] != 'pending_cancel':
                append(log, {'kind':'cancel_intent','order_id':parent['id'],'observed_at':at})
                paper.cancel(parent['id'])
            return
        elif held and parent['status'] in TERMINAL and not any(o['id'] in family for o in live_orders):
            # Bracket exits may never activate after a partial entry; liquidate only if ownership reconciles.
            if not sell_sent and at < td.reg_close - timedelta(seconds=30):
                qty, filled = Decimal(held[0]['qty']), Decimal(parent['filled_qty'])
                exits = sum((Decimal(x.get('filled_qty','0') or '0') for x in (parent.get('legs') or [])), Decimal(0))
                if qty > 0 and qty == qty.to_integral_value() and qty == filled - exits:
                    payload = dict(symbol=symbol,qty=str(int(qty)),side='sell',type='market',time_in_force='day',
                                   extended_hours=False,client_order_id=unwind_id)
                    append(log, {'kind':'cutoff_intent','client_order_id':unwind_id,'observed_at':at,'payload':payload})
                    paper.send(payload)
            return
        elif previous['date'] == td.day.isoformat() or positions or live_orders:
            return
    if positions or live_orders or not picks or (data/'KILL_SWITCH').exists() \
            or at >= td.reg_close - timedelta(minutes=15) or datetime.now(UTC) - at > timedelta(seconds=15):
        return
    for ev, e in picks:
        if ev.session != 'regular' or not ev.quote or datetime.now(UTC) - ev.quote.ts > timedelta(seconds=15):
            continue
        try:
            payload = bracket(ev,e['opportunity_id'])
        except ValueError as exc:
            append(log, {'kind':'broker_paper_skip','symbol':ev.symbol,'observed_at':at,'reason':str(exc)})
            continue
        cid = payload['client_order_id']
        if paper.lookup(cid) is not None or datetime.now(UTC) - ev.quote.ts > timedelta(seconds=15) \
                or datetime.now(UTC) >= td.reg_close - timedelta(minutes=15):
            return
        append(log, {'kind':'entry_intent','client_order_id':cid,'symbol':ev.symbol,'opportunity_id':e['opportunity_id'],
                     'observation_id':e['event_id'],'date':td.day.isoformat(),'at':at,'payload':payload})
        paper.send(payload)
        read_back = paper.lookup(cid, nested=True)
        if read_back:
            append(log, receipt(read_back))
        return


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--data', type=Path, default=Path('data/paper-worker'))
    cli.add_argument('--snapshot', type=Path)
    cli.add_argument('--calendar-file', type=Path, help='exchange calendar export, shadow only')
    cli.add_argument('--fixture-as-of', type=ts, help='offline replay only; stored separately')
    cli.add_argument('--check-account', action='store_true', help='authenticated read-only paper check')
    cli.add_argument('--every-seconds', type=int, help='periodic local bridge reads; no browser polling')
    cli.add_argument('--pilot-submit', action='store_true', help='turn on experimental regular-session paper orders')
    args = cli.parse_args(argv)
    key = os.environ.get('ALPACA_PAPER_KEY_ID','')
    secret = os.environ.get('ALPACA_PAPER_SECRET','')
    aid = os.environ.get('ALPACA_PAPER_ACCOUNT_ID','')
    if args.fixture_as_of and (args.pilot_submit or args.check_account or args.every_seconds or not args.calendar_file):
        cli.error('fixture replays are offline only and require a fixture calendar file')
    if args.pilot_submit and (not aid or args.calendar_file or not args.every_seconds or args.every_seconds > 15 or
                              os.environ.get('WICKFILL_ENABLE_PAPER_PILOT') != 'ALPACA_PAPER_ONLY'):
        cli.error('paper pilot needs a pinned dedicated account ID, an exchange calendar from Alpaca, explicit enable, and a continuous 5-15-second worker')
    if args.every_seconds is not None and args.every_seconds < 5:
        cli.error('interval must be at least five seconds')
    try:
        paper = Paper(key,secret,aid) if (args.check_account or args.pilot_submit or not args.calendar_file) else None
    except ValueError:
        print('Alpaca PAPER keys not found. Add ALPACA_PAPER_KEY_ID and ALPACA_PAPER_SECRET to .env, '
              'then load them with: set -a; source .env; set +a', file=sys.stderr)
        return 2
    if args.check_account:
        try:
            row = paper.account()
            positions, orders = paper.positions(), paper.open_orders()
        except PaperApiError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(json.dumps({'paper_api_reachable':True,'status':row.get('status'),'trading_blocked':row.get('trading_blocked'),
                          'account_id':row.get('id'),'open_positions':len(positions or []),'open_orders':len(orders or [])}))
        if positions or orders:
            print('This paper account is not empty. The pilot needs a dedicated, otherwise-empty paper account.',
                  file=sys.stderr)
        return 0
    if args.snapshot is None:
        cli.error('a separately configured, locally delivered point-in-time input snapshot is required')
    os.umask(0o077)
    data = args.data / ('fixture' if args.fixture_as_of else 'shadow')
    data.mkdir(parents=True, exist_ok=True)
    with (data/'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked_day, cal = None, None
        seen = None
        while True:
            at = args.fixture_as_of or datetime.now(UTC)
            today = at.astimezone(ET).date()
            try:
                if checked_day != today:
                    cal = (Calendar.from_alpaca(json.loads(args.calendar_file.read_text())) if args.calendar_file
                           else paper.calendar(today))
                    checked_day = today
                td = cal.get(today)
                snapshot = json.loads(args.snapshot.read_text()) if args.snapshot.exists() else {}
                published = snapshot.get('published_at')
                # Catch transport gaps without duplicating decisions every cycle on the same packet.
                token = (published, bool(published and timedelta(0) <= at - ts(published) <= timedelta(minutes=2)),
                         session_of(at, td) if td else None, today)
                picks = []
                if seen != token:
                    picks = cycle(snapshot, at, cal, data, 'historical_replay' if args.fixture_as_of else 'isolated_shadow')
                    seen = token
                if args.pilot_submit and td:
                    pilot(paper,td,at,data,picks)
            except (PaperApiError, OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                log = 'broker-paper.jsonl' if args.pilot_submit else 'comparison.jsonl'
                append(data/log, {'kind':'worker_error','observed_at':at,'reason':str(exc)})
                if not args.every_seconds or (isinstance(exc,PaperApiError) and exc.status in (401,403,429)):
                    print(f'worker stopped: {type(exc).__name__}', file=sys.stderr)
                    return 2
            if not args.every_seconds:
                return 0
            time.sleep(args.every_seconds)


if __name__ == '__main__':
    raise SystemExit(main())
