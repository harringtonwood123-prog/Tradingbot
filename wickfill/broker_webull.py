"""Thin wrapper around Webull's official OpenAPI Python SDK
(`pip install webull-openapi-python-sdk`). US region, api.webull.com.

The SDK logs access tokens at INFO level, so its loggers are forced to WARNING
here: secrets must never reach a log. Credentials come only from environment
variables (.env): WEBULL_APP_KEY, WEBULL_APP_SECRET, WEBULL_ACCOUNT_ID (optional).
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from .models import UTC
from .setup15 import Quote


def _quiet() -> None:
    for name in ("webull", "webull.core", "webull.core.client", "webull.core.http.initializer.token.token_manager"):
        logging.getLogger(name).setLevel(logging.WARNING)


class WebullError(RuntimeError):
    pass


def _json(res: Any) -> Any:
    if getattr(res, "status_code", None) != 200:
        raise WebullError(f"Webull returned HTTP {getattr(res, 'status_code', '?')}")
    return res.json()


def _first(d: Any, *keys: str) -> Any:
    if isinstance(d, dict):
        for k in keys:
            if d.get(k) not in (None, ""):
                return d[k]
    return None


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_quote(data: Any, received: datetime) -> Quote:
    """Best effort over Webull's Level 1 quote JSON. Anything missing stays None,
    so the quote gate fails closed."""
    row = data[0] if isinstance(data, list) and data else data
    if isinstance(row, dict) and isinstance(row.get("data"), (dict, list)):
        row = row["data"][0] if isinstance(row["data"], list) and row["data"] else row["data"]
    bids = _first(row, "bids", "bid_list") or []
    asks = _first(row, "asks", "ask_list") or []
    b = bids[0] if isinstance(bids, list) and bids else {}
    a = asks[0] if isinstance(asks, list) and asks else {}
    ts_raw = _first(row, "quote_time", "timestamp", "trade_time", "time")
    ts = received
    note = "time = when received"
    if ts_raw is not None:
        n = _num(ts_raw)
        if n is not None:
            ts = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, UTC)
            note = "venue time"
        else:
            try:
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).astimezone(UTC)
                note = "venue time"
            except ValueError:
                pass
    return Quote(_num(_first(b, "price")), _num(_first(a, "price")), _num(_first(b, "size", "volume")),
                 _num(_first(a, "size", "volume")), ts, f"Webull L1 ({note})", "webull")


class Webull:
    def __init__(self, app_key: str, app_secret: str, account_id: str = "", token_dir: str = "data/webull_token",
                 region: str = "us") -> None:
        if not app_key or not app_secret:
            raise WebullError("Webull keys missing: set WEBULL_APP_KEY and WEBULL_APP_SECRET in .env")
        try:
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient
            from webull.trade.trade_client import TradeClient
        except ImportError as exc:
            raise WebullError("Webull SDK not installed: pip install webull-openapi-python-sdk") from exc
        _quiet()
        client = ApiClient(app_key, app_secret, region)
        try:
            client.set_token_dir(token_dir)
        except AttributeError:
            os.environ.setdefault("WEBULL_OPENAPI_TOKEN_DIR", token_dir)
        _quiet()
        try:
            # The first run waits for you to approve the login in the Webull app (2FA).
            self.trade = TradeClient(client)
            self.data = DataClient(client)
            self.account_id = account_id or self._only_account()
        except WebullError:
            raise
        except Exception as exc:  # network, auth or 2FA failures
            raise WebullError(f"could not log in to Webull ({type(exc).__name__}: {str(exc)[:200]})") from exc

    @classmethod
    def from_env(cls) -> "Webull":
        return cls(os.environ.get("WEBULL_APP_KEY", ""), os.environ.get("WEBULL_APP_SECRET", ""),
                   os.environ.get("WEBULL_ACCOUNT_ID", ""))

    def _only_account(self) -> str:
        data = _json(self.trade.account_v2.get_account_list())
        rows = data if isinstance(data, list) else _first(data, "data", "accounts") or []
        ids = [str(_first(r, "account_id", "accountId")) for r in rows if _first(r, "account_id", "accountId")]
        if len(ids) != 1:
            raise WebullError(f"found {len(ids)} Webull accounts: set WEBULL_ACCOUNT_ID in .env")
        return ids[0]

    def quote(self, symbol: str) -> Quote:
        from webull.data.common.category import Category

        res = self.data.market_data.get_quotes(symbol, Category.US_STOCK.name, depth=1)
        return parse_quote(_json(res), datetime.now(UTC))

    def holds(self, symbol: str) -> tuple[bool, bool]:
        """(has a position, has an open order) in this symbol."""
        pos = _json(self.trade.account_v2.get_account_position(self.account_id))
        opn = _json(self.trade.order_v3.get_order_open(account_id=self.account_id))
        sym = symbol.upper()

        def mentions(blob: Any) -> bool:
            if isinstance(blob, dict):
                return any(str(v).upper() == sym for k, v in blob.items() if k in ("symbol", "ticker")) or \
                    any(mentions(v) for v in blob.values())
            if isinstance(blob, list):
                return any(mentions(v) for v in blob)
            return False

        return mentions(pos), mentions(opn)

    def preview(self, orders: list[dict[str, str]]) -> Any:
        return _json(self.trade.order_v3.preview_order(self.account_id, orders))

    def place(self, orders: list[dict[str, str]]) -> Any:
        return _json(self.trade.order_v3.place_order(self.account_id, orders))
