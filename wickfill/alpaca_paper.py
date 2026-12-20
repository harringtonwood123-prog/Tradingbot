"""A narrow Alpaca PAPER API client. No configurable URL or live route."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import UTC
from .paper_snapshot import SYMBOL, public_id
from .sessions import Calendar

PAPER = 'https://paper-api.alpaca.markets'
CID = re.compile(r'wfp-[a-f0-9]{32}\Z')
SERVER_ID = re.compile(r'[a-fA-F0-9-]{36}\Z')
TERMINAL = {'filled', 'canceled', 'expired', 'rejected'}


class PaperApiError(Exception):
    def __init__(self, status=None, detail=''):
        self.status = status
        hint = ''
        if 'CERTIFICATE_VERIFY_FAILED' in detail:
            hint = ' - on macOS run "Install Certificates.command" in your /Applications/Python 3.x folder'
        elif status in (401, 403):
            hint = ' - check the paper key ID and secret in .env (paper keys start with PK)'
        super().__init__(f'Alpaca PAPER request failed ({status or detail or "connection/response unknown"}){hint}')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward credential headers or order requests to another host


class Paper:
    def __init__(self, key: str, secret: str, account_id: str = '', opener=None):
        if not key or not secret or '\n' in key + secret or '\r' in key + secret:
            raise ValueError('valid paper credentials required')
        self.account_id = account_id
        self.headers = {'APCA-API-KEY-ID': key, 'APCA-API-SECRET-KEY': secret, 'Content-Type':'application/json'}
        self.opener = opener if opener is not None else build_opener(NoRedirect())

    def _request(self, verb, path, *, query=None, payload=None):
        url = PAPER + path + ('?' + urlencode(query) if query else '')
        body = json.dumps(payload).encode() if payload is not None else None
        try:
            with self.opener.open(Request(url, data=body, headers=self.headers, method=verb), timeout=6) as reply:
                raw = reply.read(2_000_000)
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            raise PaperApiError(exc.code) from None
        except URLError as exc:
            raise PaperApiError(detail=f'{type(exc.reason).__name__}: {exc.reason}'[:200]) from None
        except (OSError, ValueError) as exc:
            raise PaperApiError(detail=type(exc).__name__) from None

    def account(self, require_match=False):
        row = self._request('GET', '/v2/account')
        if require_match and (not self.account_id or row.get('id') != self.account_id or
                              row.get('status') != 'ACTIVE' or row.get('trading_blocked') is not False):
            raise ValueError('dedicated active PAPER account was not confirmed or trading is blocked')
        return row

    def calendar(self, day):
        rows = self._request('GET', '/v2/calendar', query={'start':day-timedelta(days=14), 'end':day})
        return Calendar.from_alpaca(rows)

    def lookup(self, cid, nested=False):
        if not CID.fullmatch(cid):
            raise ValueError('not a worker-generated client order ID')
        try:
            row = self._request('GET', '/v2/orders:by_client_order_id', query={'client_order_id':cid})
        except PaperApiError as exc:
            if exc.status == 404:
                return None
            raise
        if row.get('client_order_id') != cid:
            raise ValueError('client ID mismatch')
        if nested:
            oid = row['id']
            if not SERVER_ID.fullmatch(oid):
                raise ValueError('bad provider order ID')
            row = self._request('GET', '/v2/orders/' + oid, query={'nested':'true'})
            if row.get('client_order_id') != cid:
                raise ValueError('client ID mismatch on nested order')
        return row

    def open_orders(self):
        return self._request('GET', '/v2/orders', query={'status':'open', 'limit':500})

    def positions(self):
        return self._request('GET', '/v2/positions')

    def cancel(self, oid):
        if not SERVER_ID.fullmatch(oid):
            raise ValueError('bad provider order ID')
        return self._request('DELETE', '/v2/orders/' + oid)

    def send(self, payload):
        if not CID.fullmatch(payload['client_order_id']) or not SYMBOL.fullmatch(payload['symbol']):
            raise ValueError('bad worker order identity')
        if payload['extended_hours'] is not False or payload['time_in_force'] != 'day':
            raise ValueError('v1 broker runner only supports regular-session paper day orders')
        if payload['side'] == 'buy':
            if payload.get('order_class') != 'bracket' or payload['type'] != 'limit':
                raise ValueError('paper entry must be a limit bracket')
        elif payload['side'] != 'sell' or payload['type'] != 'market' or 'order_class' in payload:
            raise ValueError('only standalone paper market sells for explicit liquidation')
        return self._request('POST', '/v2/orders', payload=payload)


def client_id(opportunity, leg):
    return 'wfp-' + public_id('wkf-paper', opportunity, leg)


def prices(price):
    val = Decimal(str(price))
    p = val.quantize(Decimal('.01' if val >= 1 else '.0001'))
    if p != val or p <= 0:
        raise ValueError('the exact modeled price is off Alpaca tick size; no silent rounding')
    return format(p, 'f')


def bracket(ev, opportunity):
    d = ev.arms['baseline']
    if not d.entered or ev.session != 'regular':
        raise ValueError('no regular-session quote-supported baseline entry')
    return dict(symbol=ev.symbol, qty=str(d.shares), side='buy', type='limit', time_in_force='day',
                extended_hours=False, order_class='bracket', limit_price=prices(d.entry),
                stop_loss={'stop_price':prices(ev.stop)}, take_profit={'limit_price':prices(ev.target)},
                client_order_id=client_id(opportunity, 'entry'))


def fill_summary(order):
    return {k: order.get(k) for k in ('id', 'client_order_id', 'symbol', 'side', 'status', 'qty',
            'filled_qty', 'filled_avg_price', 'filled_at', 'submitted_at', 'updated_at')}


def receipt(order, source='GET Alpaca PAPER order'):
    return {'kind':'broker_paper_receipt','lane':'alpaca_paper_execution','source':source,
            'observed_at':datetime.now(UTC), 'simulated_execution_only':True,
            'counts_as_modeled_round_trip':False, **fill_summary(order),
            'legs':[fill_summary(x) for x in order.get('legs') or []]}
