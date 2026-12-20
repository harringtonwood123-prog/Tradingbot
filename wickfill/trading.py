"""Verdicts and the guarded order plan for the `trade` command.

Everything here is pure: no network, no clock, no secrets. The broker module
sends an order only after these guards pass AND the person types the
confirmation phrase AND live trading is switched on twice (config + env var).
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

from .setup15 import CheckConfig, Evaluation

LIVE_ENV = "WICKFILL_LIVE_TRADING"
LIVE_ENV_VALUE = "I_UNDERSTAND_REAL_MONEY"
_NS = uuid.UUID("6f1c7a52-6d0e-4d38-9a51-2f6a4b8f0c11")


@dataclass
class TradingConfig:
    broker: str = "webull"
    live_enabled: bool = False  # real orders also need WICKFILL_LIVE_TRADING=I_UNDERSTAND_REAL_MONEY
    kill_switch: bool = False  # true = refuse every order (a file data/KILL_SWITCH does the same)
    max_risk_per_trade: float = 30.0  # dollars between entry and stop, times shares
    max_position_value: float = 300.0
    max_shares: int = 2000
    max_trades_per_day: int = 3
    max_daily_loss: float = 60.0  # risk committed today (sent orders x their stop risk) may not exceed this
    regular_session_only: bool = True
    combo_trading_session: str = "N"  # value Webull's own combo-order sample uses
    min_minutes_before_close: int = 15


def tick(price: float) -> float:
    return 0.01 if price >= 1 else 0.0001


def round_down(price: float) -> float:
    t = tick(price)
    return math.floor(price / t + 1e-9) * t


def round_up(price: float) -> float:
    t = tick(price)
    return math.ceil(price / t - 1e-9) * t


def buy_zone(ev: Evaluation, cfg: CheckConfig) -> tuple[float, float] | None:
    """(lowest, highest) entry price that still passes the chart gates, or None."""
    if ev.trigger is None or ev.target is None or ev.stop is None:
        return None
    t, s, trig = ev.target, ev.stop, ev.trigger
    hi = min((t + cfg.min_rr * s) / (1 + cfg.min_rr), trig + cfg.max_progress * (t - trig))
    lo = max(trig, s / (1 - cfg.min_stop_pct))
    return (lo, hi) if hi > lo else None


def verdict(ev: Evaluation, cfg: CheckConfig) -> tuple[str, str]:
    """('BUY' | 'WAIT' | 'AVOID', one-line explanation). BUY only when every gate passed."""
    s = ev.state
    zone = buy_zone(ev, cfg)
    zone_txt = f" Buy zone {zone[0]:.4f}-{zone[1]:.4f}, stop {ev.stop:.4f}, target {ev.target:.4f}." if zone and ev.stop and ev.target else ""
    if s == "PAPER_ENTRY_PROVISIONAL":
        b = ev.arms["baseline"]
        return "BUY", (f"All gates pass at the ask {b.entry}: {b.shares} shares, stop {ev.stop:.4f}, "
                       f"take profit {ev.target:.4f}, R:R {b.rr:.2f}.")
    if s in ("REJECTED", "WATCH_NO_WICK"):
        return "AVOID", (ev.reasons[0] if ev.reasons else "no setup") + "."
    if s == "WATCH_NO_DATA":
        return "AVOID", "No fresh data for this session, so nothing can be verified."
    if s == "WATCH_UNDER_TRIGGER":
        return "WAIT", f"Wait for a 15m candle to close above {ev.trigger:.4f}; target {ev.target:.4f}."
    if s == "WATCH_NEAR_MISS":
        return "WAIT", "Close, but " + "; ".join(ev.reasons) + "." + zone_txt
    return "WAIT", "; ".join(ev.reasons) + "." + zone_txt


@dataclass
class DayState:
    trades_today: int = 0
    risk_committed_today: float = 0.0
    last_trade_risk: float | None = None
    symbol_sent_today: bool = False
    broker_position: bool | None = None  # None = could not check
    broker_open_order: bool | None = None
    already_sent: bool = False
    kill_file: bool = False


@dataclass
class OrderPlan:
    symbol: str
    shares: int
    entry_limit: float
    take_profit: float
    stop: float
    risk: float
    value: float
    ids: dict[str, str] = field(default_factory=dict)
    capped_by: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers and self.shares > 0


def client_ids(setup_key: str) -> dict[str, str]:
    """Deterministic ids, so a retry of the same setup can never become a second order."""
    return {leg: uuid.uuid5(_NS, f"{setup_key}|{leg}").hex for leg in ("entry", "take_profit", "stop_loss")}


def plan_order(ev: Evaluation, setup_key: str, minutes_to_close: float, day: DayState,
               tcfg: TradingConfig) -> OrderPlan:
    b = ev.arms.get("baseline")
    entry = round_up(b.entry) if b and b.entry else 0.0
    stop = round_down(ev.stop or 0.0)
    tp = round_down(ev.target or 0.0)
    plan = OrderPlan(ev.symbol, b.shares if b else 0, entry, tp, stop, 0.0, 0.0, client_ids(setup_key))
    if ev.state != "PAPER_ENTRY_PROVISIONAL" or not b:
        plan.blockers.append(f"verdict is not BUY (state {ev.state})")
        return plan
    per_share = entry - stop
    if per_share <= 0 or tp <= entry:
        plan.blockers.append("rounded prices leave no room between stop, entry and target")
        return plan
    caps = {"strategy size": b.shares,
            "max shares": tcfg.max_shares,
            "max position value": math.floor(tcfg.max_position_value / entry),
            "max risk per trade": math.floor(tcfg.max_risk_per_trade / per_share)}
    if day.last_trade_risk is not None:
        caps["no size increase after an earlier trade today"] = math.floor(day.last_trade_risk / per_share)
    plan.shares = min(caps.values())
    plan.capped_by = [k for k, v in caps.items() if v == plan.shares]
    plan.risk = plan.shares * per_share
    plan.value = plan.shares * entry
    bl = plan.blockers
    if tcfg.kill_switch or day.kill_file:
        bl.append("kill switch is on")
    if plan.shares < 1:
        bl.append("size after hard limits is zero")
    if tcfg.regular_session_only and ev.session != "regular":
        bl.append("orders with a stop and take profit are only sent in the regular session")
    if minutes_to_close < tcfg.min_minutes_before_close:
        bl.append(f"less than {tcfg.min_minutes_before_close} minutes to the close")
    if day.already_sent:
        bl.append("an order for this exact setup was already sent (idempotent id)")
    if day.trades_today >= tcfg.max_trades_per_day:
        bl.append(f"max trades per day ({tcfg.max_trades_per_day}) reached")
    if day.risk_committed_today + plan.risk > tcfg.max_daily_loss + 1e-9:
        bl.append(f"daily loss limit: {day.risk_committed_today:.2f} already at risk today + {plan.risk:.2f} "
                  f"would exceed {tcfg.max_daily_loss:.2f}")
    if day.symbol_sent_today:
        bl.append("already traded this symbol today (no adding or averaging down)")
    if day.broker_position is None or day.broker_open_order is None:
        bl.append("could not confirm with the broker that you hold no position or open order in this symbol")
    elif day.broker_position or day.broker_open_order:
        bl.append("you already hold this symbol or have an open order in it (no averaging down)")
    return plan


def combo_payload(plan: OrderPlan, tcfg: TradingConfig) -> list[dict[str, str]]:
    """Webull OpenAPI v3 combo order: limit buy + take-profit limit sell + stop-loss sell."""
    def fmt(p: float) -> str:
        return f"{p:.2f}" if p >= 1 else f"{p:.4f}"

    base = {"symbol": plan.symbol, "instrument_type": "EQUITY", "market": "US", "quantity": str(plan.shares),
            "support_trading_session": tcfg.combo_trading_session, "entrust_type": "QTY", "time_in_force": "DAY"}
    return [
        {**base, "client_order_id": plan.ids["entry"], "combo_type": "MASTER", "order_type": "LIMIT",
         "limit_price": fmt(plan.entry_limit), "side": "BUY"},
        {**base, "client_order_id": plan.ids["take_profit"], "combo_type": "STOP_PROFIT", "order_type": "LIMIT",
         "limit_price": fmt(plan.take_profit), "side": "SELL"},
        {**base, "client_order_id": plan.ids["stop_loss"], "combo_type": "STOP_LOSS", "order_type": "STOP_LOSS",
         "stop_price": fmt(plan.stop), "side": "SELL"},
    ]
