from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from wickfill.alpaca_paper import PAPER, NoRedirect, Paper, PaperApiError, bracket
from wickfill.models import UTC
from wickfill.paper_snapshot import assess, comparison, pool, ts
from wickfill.paper_worker import cycle, read_events
from wickfill.sessions import BAR, Calendar, ET
from test_check import AS_OF, CAL, CASE_A, PRIOR


def fixture():
    symbol = 'TEST'
    at = AS_OF + timedelta(seconds=10)
    row = dict(symbol=symbol, source='Webull', exchange='NASDAQ', market='US', session='regular',
               price=1.20, change=.20, volume=2_000_001, event_at=at.isoformat(), observed_at=at.isoformat())
    bars = [dict(symbol=symbol,start=b.ts.isoformat(),observed_at=(b.ts+BAR).isoformat(),
                 open=b.open,high=b.high,low=b.low,close=b.close,volume=b.volume) for b in PRIOR+CASE_A]
    quote = dict(symbol=symbol, event_at=AS_OF.isoformat(), observed_at=at.isoformat(),
                 bid=1.19, ask=1.20, bid_size=400, ask_size=250, size_unit='shares',
                 venue='Synthetic EDGX', source='fixture', feed='fixture')
    status = dict(symbol=symbol, event_at=AS_OF.isoformat(), observed_at=at.isoformat(),
                  halt='trading', filings='clear', source='fixture')
    market = dict(bars=bars,bars_source='fixture',quote=quote,status=status)
    snapshot = dict(published_at=at.isoformat(),candidates=[row],market={symbol:market})
    return at,row,market,snapshot


def test_pass_and_quote_size_rejection():
    at,r,m,_ = fixture()
    ev, _, _, why, known = assess(r,m,at,CAL)
    event = comparison(r,m,at,ev,why,known,'historical_replay')
    assert ev.state == 'PAPER_ENTRY_PROVISIONAL' and event['size'] == 250
    assert event['signal_rr'] == pytest.approx(2.142857)
    assert not event['complete_trade'] and not event['verified_broker_paper_fill']
    m['quote']['ask_size'] = 249
    assert assess(r,m,at,CAL)[0].state == 'QUOTE_UNSUPPORTED'
    m['quote']['ask_size'] = 500
    m['quote']['ask'] = 1.23
    assert assess(r,m,at,CAL)[0].arms['baseline'].rr == pytest.approx(1.20)


def test_no_peek_prefix_invariance_against_future_bar_and_revision():
    at,r,m,_ = fixture()
    original = assess(r,m,at,CAL)
    extended = deepcopy(m)
    future = at + timedelta(minutes=45)
    extended['bars'].append(dict(m['bars'][-1], observed_at=future.isoformat(),high=3.99,close=3.0))
    extended['bars'].append(dict(m['bars'][-1], start=(future-BAR).isoformat(),observed_at=future.isoformat(),high=5.0))
    modified = assess(r,extended,at,CAL)
    assert original == modified
    a, b = [comparison(r,x,at,z[0],z[3],z[4],'historical_replay') for x,z in ((m,original),(extended,modified))]
    del a['recorded_at']; del b['recorded_at']; assert a == b


@pytest.mark.parametrize('change', [
    {'event_at':'2026-03-10T14:15:00Z'}, {'observed_at':'2026-03-10T15:00:00Z'},
    {'symbol':'WRONG'}, {'ask_size':0}, {'size_unit':'lots'}, {'bid':float('nan')},
])
def test_bad_quotes_never_enter(change):
    at,r,m,_ = fixture()
    m['quote'].update(change)
    assert not assess(r,m,at,CAL)[0].arms['baseline'].entered


def test_missing_official_close_and_stale_rank():
    at,r,m,_ = fixture()
    m['bars'] = m['bars'][1:]
    assert assess(r,m,at,CAL)[0].state == 'WATCH_NO_DATA'
    assert pool([dict(r,volume=2_000_000)],at,'regular')[0] == []
    assert pool([dict(r,event_at=(at-timedelta(days=1)).isoformat())],at,'regular')[0] == []
    assert pool([r],at,'premarket')[0] == []


def test_private_shadow_sinks_provisional_not_broker(tmp_path):
    at,_,_,snap = fixture()
    assert len(cycle(snap,at,CAL,tmp_path,'historical_replay')) == 1
    assert len(cycle(snap,at+timedelta(seconds=30),CAL,tmp_path,'historical_replay')) == 1
    rows=list(read_events(tmp_path/'comparison.jsonl'))
    assert len(rows) == 2 and rows[0]['opportunity_id'] == rows[1]['opportunity_id']
    assert rows[1]['kind'] == 'candidate_quote_recheck'
    assert not (tmp_path/'broker-paper.jsonl').exists()


def test_cutoff_quote_after_regular_close_never_backfills(tmp_path):
    at,r,m,snap = fixture()
    cycle(snap,at,CAL,tmp_path,'isolated_shadow')
    cutoff=CAL.get(at.astimezone(ET).date()).reg_close
    later=cutoff+timedelta(seconds=5)
    m['quote'].update(event_at=later.isoformat(),observed_at=later.isoformat(),bid=1.35,ask=1.36)
    m['status'].update(event_at=later.isoformat(),observed_at=later.isoformat())
    snap['published_at']=later.isoformat()
    cycle(snap,later,CAL,tmp_path,'isolated_shadow')
    exits=[x for x in read_events(tmp_path/'comparison.jsonl') if x['kind']=='exit_leg']
    assert len(exits)==3 and all(x['status']=='unsupported' and x['leg']=='session_cutoff' for x in exits)


def test_no_holiday_fallback(tmp_path):
    at,_,_,snap=fixture()
    assert not cycle(snap,at,Calendar(),tmp_path,'historical_replay')


def test_paper_adapter_pin_no_redirect_and_no_ext_hours():
    class Reply:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,n): return b'{"id":"paper-id","status":"ACTIVE","trading_blocked":false}'
    class Mock:
        def open(self,req,timeout):
            assert req.full_url.startswith(PAPER+'/v2/')
            return Reply()
    p = Paper('test','secret','paper-id',Mock())
    assert p.account(True)['id']=='paper-id'
    with pytest.raises(ValueError): Paper('test','secret','different-paper',Mock()).account(True)
    assert NoRedirect().redirect_request(None,None,None,None,None,None) is None
    at,r,m,_=fixture()
    ev=assess(r,m,at,CAL)[0]
    order = bracket(ev,'fixture')
    assert order['limit_price']=='1.20' and order['extended_hours'] is False
    with pytest.raises(ValueError): p.send(dict(order,extended_hours=True))


def test_unknown_submit_is_not_retried(tmp_path,monkeypatch):
    from wickfill.paper_worker import pilot
    import wickfill.paper_worker as worker
    at,r,m,_=fixture()
    ev=assess(r,m,at,CAL)[0]
    td=CAL.get(at.astimezone(ET).date())
    monkeypatch.setattr(worker,'datetime',SimpleNamespace(now=lambda _:at))
    class Fake:
        calls=0
        def account(self,require_match): pass
        def open_orders(self): return []
        def positions(self): return []
        def lookup(self,*args,**kwargs): return None
        def send(self,payload): self.calls+=1; raise PaperApiError()
    p=Fake()
    picks=[(ev,{'opportunity_id':'fixture','event_id':'observed'})]
    with pytest.raises(PaperApiError): pilot(p,td,at,tmp_path,picks)
    pilot(p,td,at,tmp_path,picks)
    assert p.calls==1
