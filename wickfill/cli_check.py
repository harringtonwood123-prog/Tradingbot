"""CLI for the read-only check workflow: check, exit-check, review, ledger, report.

No command here places, routes or cancels an order, and none sends an alert.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config, load_config
from .models import UTC

SESSIONS = ("premarket", "regular", "afterhours")


def _cfg(args: argparse.Namespace) -> Config:
    path = args.config or ("config.yaml" if Path("config.yaml").exists() else None)
    return load_config(path)


def _alpaca(cfg: Config) -> Any:
    from .cli import load_env
    from .providers.alpaca import AlpacaData

    load_env()
    feed = cfg.data.check_bars_feed or cfg.data.feed
    return AlpacaData(os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", ""),
                      feed=feed, base_url=cfg.data.alpaca_data_url, trading_url=cfg.data.alpaca_trading_url)


def _calendar(alpaca: Any, around: datetime) -> tuple[Any, str]:
    from .sessions import Calendar

    try:
        rows = alpaca.calendar(around - timedelta(days=14), around + timedelta(days=1))
        return Calendar.from_alpaca(rows), "Alpaca exchange calendar"
    except Exception as exc:
        return Calendar(), f"calendar unavailable ({type(exc).__name__}): weekday guess"


def parse_when(text: str | None, tz: ZoneInfo, today: date) -> datetime | None:
    """'now', 'HH:MM[:SS]' (today, local zone) or an ISO datetime (local zone if naive)."""
    if not text:
        return None
    if text == "now":
        return datetime.now(UTC)
    try:
        t = time.fromisoformat(text)
        return datetime.combine(today, t, tz).astimezone(UTC)
    except ValueError:
        pass
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def manual_quote(args: argparse.Namespace, tz: ZoneInfo, today: date) -> Any:
    """--quote "BID ASK BIDSIZE ASKSIZE" with --quote-time and --venue: what your broker shows.
    Missing pieces stay missing, so the quote fails closed."""
    from .setup15 import Quote

    if not args.quote:
        return None
    parts = args.quote.replace(",", " ").split()
    vals: list[float | None] = []
    for p in parts[:4]:
        try:
            vals.append(float(p))
        except ValueError:
            vals.append(None)
    vals += [None] * (4 - len(vals))
    return Quote(vals[0], vals[1], vals[2], vals[3], parse_when(args.quote_time, tz, today),
                 args.venue or "", "manual")


def _quote_for(args: argparse.Namespace, alpaca: Any, symbol: str, tz: ZoneInfo, today: date,
               notes: list[str]) -> Any:
    from .setup15 import Quote

    if args.quote:
        return manual_quote(args, tz, today)
    if args.alpaca_quote:
        try:
            q = alpaca.latest_quote(symbol)
            notes.append(f"quote from Alpaca {alpaca.feed.upper()} feed: one data source, may not be the national "
                         "best bid/offer; size units not verified")
            return Quote(q["bid"], q["ask"], q["bid_size"], q["ask_size"], q["ts"], q["venue"], f"alpaca-{alpaca.feed}")
        except Exception as exc:
            notes.append(f"Alpaca quote failed ({type(exc).__name__}): no quote used")
    return None


def _add_quote_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--quote", help='quote you read from your broker: "BID ASK BIDSIZE ASKSIZE" (sizes in shares)')
    p.add_argument("--quote-time", help="when that quote was shown: now, HH:MM:SS (local zone) or ISO time")
    p.add_argument("--venue", help="where the quote came from, e.g. 'Webull NBBO' or 'EDGX'")
    p.add_argument("--alpaca-quote", action="store_true", help="use Alpaca's latest quote on your feed instead")


def cmd_check(args: argparse.Namespace) -> int:
    from .checkrun import auto_flags, format_evaluation, run_check
    from .cli import DISCLAIMER, _clean_tickers
    from .ledger import Ledger
    from .providers.edgar import Edgar
    from .setup15 import Flags

    cfg = _cfg(args)
    tz = ZoneInfo(cfg.display.local_tz)
    try:
        alpaca = _alpaca(cfg)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    tickers = _clean_tickers([t for raw in args.tickers for t in raw.replace(",", " ").split()])
    if not tickers:
        print("Give one or more tickers, e.g. python -m wickfill check ABCD", file=sys.stderr)
        return 2
    if args.quote and len(tickers) != 1:
        print("--quote applies to one ticker at a time.", file=sys.stderr)
        return 2
    now = datetime.now(UTC)
    as_of = parse_when(args.as_of, tz, now.astimezone(tz).date()) or now
    mode = "prospective" if abs((now - as_of).total_seconds()) < 300 else "replay"
    calendar, cal_label = _calendar(alpaca, as_of)
    edgar = None
    try:
        edgar = Edgar(os.environ.get("SEC_USER_AGENT", ""))
    except ValueError:
        pass
    feed = alpaca.feed.upper()
    delay = cfg.data.check_bars_delay_minutes
    data_label = f"Alpaca 15m bars, {feed} feed" + (f", {delay} min delayed" if delay else "") + f"; {cal_label}"
    ledger = None if args.no_ledger else Ledger(cfg.ledger_path)
    print(DISCLAIMER)
    if mode == "replay":
        print("REPLAY (as-of time in the past): rows are labelled replay and kept out of results.")
    for sym in tickers:
        notes: list[str] = []
        local_today = as_of.astimezone(tz).date()
        quote = _quote_for(args, alpaca, sym, tz, local_today, notes) if mode == "prospective" or args.quote else None
        if args.filings == "auto":
            flags, fnotes = auto_flags(sym, edgar, alpaca, as_of.date(), cfg.check, args.halt)
            notes += fnotes
        else:
            flags = Flags(halt=args.halt, filings=args.filings)
        try:
            ev, ctx = run_check(sym, as_of, alpaca, calendar, quote, flags, cfg.check, args.session, delay)
        except Exception as exc:
            print(f"\n{sym}: data request failed: {exc}")
            continue
        ctx.notes += notes
        print()
        print(format_evaluation(ev, ctx, tz, data_label))
        from .trading import verdict
        v, why = verdict(ev, cfg.check)
        print(f"  VERDICT: {v} - {why}")
        if ledger is not None and ctx.day is not None and ctx.cutoff is not None:
            _, is_new, lnotes = ledger.record_check(ev, now, mode, args.source, data_label,
                                                    ctx.day.day.isoformat(), ctx.cutoff)
            for n in lnotes:
                print(f"  ledger: {n}")
    return 0


def cmd_exit_check(args: argparse.Namespace) -> int:
    from .cli import DISCLAIMER
    from .exits import evaluate_exit
    from .ledger import Ledger
    from .sessions import closed

    cfg = _cfg(args)
    tz = ZoneInfo(cfg.display.local_tz)
    ledger = Ledger(cfg.ledger_path)
    positions = ledger.open_positions(args.symbol.upper() if args.symbol else None)
    if not positions:
        print("No open provisional paper positions.")
        return 0
    if args.quote and len({p.symbol for p in positions}) != 1:
        print("--quote applies to one symbol: add --symbol.", file=sys.stderr)
        return 2
    try:
        alpaca = _alpaca(cfg)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(DISCLAIMER)
    now = datetime.now(UTC)
    delay = cfg.data.check_bars_delay_minutes
    by_symbol: dict[str, list[Any]] = {}
    for p in positions:
        by_symbol.setdefault(p.symbol, []).append(p)
    for sym, plist in by_symbol.items():
        notes: list[str] = []
        quote = _quote_for(args, alpaca, sym, tz, now.astimezone(tz).date(), notes)
        start = min(p.entry_ts for p in plist) - timedelta(minutes=15)
        try:
            bars = closed(alpaca.bars(sym, "15Min", start, now - timedelta(minutes=delay)), now)
        except Exception as exc:
            print(f"{sym}: bar request failed ({exc}); nothing graded")
            continue
        for p in plist:
            res = evaluate_exit(p, bars, quote, now, cfg.check)
            ledger.save_exit(res.position, res.legs)
            q = res.position
            print(f"{sym} [{p.arm}] #{p.id}: {q.status}  remaining {q.remaining}/{q.shares}  stop {q.stop:.4f}  "
                  f"target {q.target:.4f}")
            for leg in res.legs:
                where = f"at {leg.price}" if leg.supported else "UNSUPPORTED"
                print(f"   {leg.kind} {leg.filled}/{leg.requested} {where}: {leg.reason}")
            for n in res.notes + notes:
                print(f"   note: {n}")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    """Grade watch rows (setups with no baseline paper entry) from the tape only."""
    import json

    from .exits import watch_outcome
    from .ledger import Ledger
    from .sessions import Calendar, ET, closed

    cfg = _cfg(args)
    ledger = Ledger(cfg.ledger_path)
    day = args.date or datetime.now(ET).date().isoformat()
    rows = ledger.rows(
        "SELECT s.* FROM setups s WHERE s.trade_date=? AND s.id NOT IN "
        "(SELECT setup_id FROM positions WHERE arm='baseline')", (day,))
    if not rows:
        print(f"No watch rows for {day}.")
        return 0
    try:
        alpaca = _alpaca(cfg)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    now = datetime.now(UTC)
    cal, _ = _calendar(alpaca, datetime.fromisoformat(day).replace(tzinfo=UTC))
    td = cal.get(date.fromisoformat(day)) or Calendar().get(date.fromisoformat(day))
    for s in rows:
        obs = ledger.rows("SELECT * FROM observations WHERE setup_id=? AND stop IS NOT NULL ORDER BY id LIMIT 1",
                          (s["id"],))
        if not obs or td is None:
            ledger.save_watch(s["id"], "UNGRADABLE", None, None, now)
            print(f"{s['symbol']} wick {s['wick_ts']}: UNGRADABLE (no stop/reference recorded)")
            continue
        o = obs[0]
        first = datetime.fromisoformat(o["as_of"])
        cutoff = td.post_close if s["session"] == "afterhours" else td.reg_close
        bars = closed(alpaca.bars(s["symbol"], "15Min", first - timedelta(minutes=15), min(now, cutoff)), now)
        outcome, r, at = watch_outcome(bars, first, o["chart_close"], o["stop"], o["target"], cutoff)
        ledger.save_watch(s["id"], outcome, r, at, now)
        rtxt = "" if r is None else f" {r:+.2f}R vs the bar-close reference"
        print(f"{s['symbol']} [{s['session']}] first state {s['first_state']}: {outcome}{rtxt} "
              f"(tape only, not a trade; reasons {json.loads(o['reasons'] or '[]')})")
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    from .ledger import Ledger

    cfg = _cfg(args)
    ledger = Ledger(cfg.ledger_path)
    print("Recent checks:")
    for r in ledger.rows("SELECT observed_at, symbol, session, state, mode, trigger, stop, target, ask FROM "
                         "observations ORDER BY id DESC LIMIT ?", (args.limit,)):
        print(f"  {r['observed_at'][:19]} {r['symbol']:<6} {r['session']:<10} {r['state']:<24} {r['mode']:<11} "
              f"trig {r['trigger'] or '-'} stop {r['stop'] or '-'} tgt {r['target'] or '-'} ask {r['ask'] or '-'}")
    print("Positions (modeled, never sent to a broker):")
    for r in ledger.rows("SELECT * FROM positions ORDER BY id DESC LIMIT ?", (args.limit,)):
        print(f"  #{r['id']} {r['symbol']:<6} {r['arm']:<10} {r['status']:<11} {r['remaining']}/{r['shares']} "
              f"entry {r['entry']} stop {r['stop']} target {r['target']} {r['mode']} {r['unsupported_reason'] or ''}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from .ledger import Ledger
    from .report import format_report

    cfg = _cfg(args)
    print(format_report(Ledger(cfg.ledger_path), cfg.fees, "replay" if args.replay else "prospective"))
    return 0


def _audit(event: str, **data: Any) -> None:
    import json

    Path("data").mkdir(exist_ok=True)
    row = {"at": datetime.now(UTC).isoformat(), "event": event, **data}
    with open("data/audit.jsonl", "a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def cmd_trade(args: argparse.Namespace) -> int:
    """Assess one ticker, give a verdict, and (only if everything passes) offer a
    Webull entry with take profit and stop loss attached."""
    from .broker_webull import Webull, WebullError
    from .checkrun import auto_flags, format_evaluation, run_check
    from .cli import DISCLAIMER
    from .ledger import Ledger
    from .providers.edgar import Edgar
    from .setup15 import Flags
    from .trading import LIVE_ENV, LIVE_ENV_VALUE, DayState, combo_payload, plan_order, verdict

    cfg = _cfg(args)
    tcfg = cfg.trading
    tz = ZoneInfo(cfg.display.local_tz)
    sym = args.ticker.upper().strip()
    try:
        alpaca = _alpaca(cfg)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    live = tcfg.live_enabled and os.environ.get(LIVE_ENV) == LIVE_ENV_VALUE
    mode = "LIVE" if live else "DRY_RUN"
    print(DISCLAIMER)
    print("MODE: LIVE - real orders after you confirm" if live else
          "MODE: DRY RUN - nothing is sent (live needs trading.live_enabled: true AND "
          f"{LIVE_ENV}={LIVE_ENV_VALUE})")

    webull = None
    try:
        webull = Webull.from_env()
    except WebullError as exc:
        if live:
            print(f"Cannot trade live: {exc}", file=sys.stderr)
            return 1
        print(f"note: Webull not connected ({exc}); dry run continues")

    now = datetime.now(UTC)
    notes: list[str] = []
    quote = None
    if args.quote:
        quote = manual_quote(args, tz, now.astimezone(tz).date())
    elif webull is not None:
        try:
            quote = webull.quote(sym)
            notes.append("quote from Webull Level 1; check that sizes are shares, not 100-share lots")
        except Exception as exc:
            notes.append(f"Webull quote failed ({type(exc).__name__}): no quote, so no entry")
    edgar = None
    try:
        edgar = Edgar(os.environ.get("SEC_USER_AGENT", ""))
    except ValueError:
        pass
    if args.filings == "auto":
        flags, fnotes = auto_flags(sym, edgar, alpaca, now.date(), cfg.check, args.halt)
        notes += fnotes
    else:
        flags = Flags(halt=args.halt, filings=args.filings)
    calendar, cal_label = _calendar(alpaca, now)
    ev, ctx = run_check(sym, now, alpaca, calendar, quote, flags, cfg.check, "regular",
                        cfg.data.check_bars_delay_minutes)
    ctx.notes += notes
    print()
    print(format_evaluation(ev, ctx, tz, f"Alpaca 15m bars ({alpaca.feed.upper()}); {cal_label}"))
    v, why = verdict(ev, cfg.check)
    print(f"\n  VERDICT: {v} - {why}")
    ledger = Ledger(cfg.ledger_path)
    if ctx.day is not None and ctx.cutoff is not None:
        ledger.record_check(ev, now, "prospective", args.source, "Alpaca 15m", ctx.day.day.isoformat(), ctx.cutoff)
    if v != "BUY" or ctx.day is None or ev.wick is None:
        return 0

    trade_date = ctx.day.day.isoformat()
    key = f"{sym}|{trade_date}|{ev.session}|{ev.wick.ts.isoformat()}"
    todays = ledger.day_orders(trade_date, mode)
    day = DayState(trades_today=len(todays), risk_committed_today=sum(r["risk"] or 0 for r in todays),
                   last_trade_risk=todays[-1]["risk"] if todays else None,
                   symbol_sent_today=any(r["symbol"] == sym for r in todays),
                   already_sent=ledger.order_sent(key, mode), kill_file=Path("data/KILL_SWITCH").exists())
    if webull is not None:
        try:
            day.broker_position, day.broker_open_order = webull.holds(sym)
        except Exception as exc:
            notes.append(f"position check failed ({type(exc).__name__})")
    elif not live:
        day.broker_position = day.broker_open_order = False  # dry run without a broker: nothing to check
    minutes = (ctx.day.reg_close - now).total_seconds() / 60
    plan = plan_order(ev, key, minutes, day, tcfg)
    print(f"\n  ORDER PLAN ({mode}): BUY {plan.shares} {sym} limit {plan.entry_limit:.4f} | take profit "
          f"{plan.take_profit:.4f} | stop loss {plan.stop:.4f}")
    print(f"  risk ${plan.risk:.2f}  position ${plan.value:.2f}  size set by: {', '.join(plan.capped_by)}")
    if not plan.ok:
        for b in plan.blockers:
            print(f"  BLOCKED: {b}")
        _audit("blocked", mode=mode, symbol=sym, setup=key, blockers=plan.blockers)
        return 0
    orders = combo_payload(plan, tcfg)
    if not live:
        ledger.save_order(key, mode, sym, trade_date, now, plan.shares, plan.entry_limit, plan.take_profit,
                          plan.stop, plan.risk, plan.ids, "DRY_RUN", orders)
        _audit("dry_run", symbol=sym, setup=key, orders=orders)
        print("  Dry run: this is the order that WOULD be sent. Nothing was sent.")
        return 0

    assert webull is not None
    try:
        preview = webull.preview(orders)
    except Exception as exc:
        print(f"  Webull preview failed ({exc}); nothing sent.")
        _audit("preview_failed", symbol=sym, setup=key, error=str(exc))
        return 1
    print(f"  Webull preview: {preview}")
    phrase = f"YES {sym} {plan.shares}"
    try:
        typed = input(f"  Type '{phrase}' to send this REAL order (anything else cancels): ").strip()
    except (EOFError, KeyboardInterrupt):
        typed = ""
    if typed != phrase:
        print("  Cancelled. Nothing sent.")
        _audit("cancelled", symbol=sym, setup=key)
        return 0
    try:
        res = webull.place(orders)
        status = "SENT"
    except Exception as exc:
        res, status = {"error": str(exc)}, "FAILED"
    ledger.save_order(key, mode, sym, trade_date, datetime.now(UTC), plan.shares, plan.entry_limit,
                      plan.take_profit, plan.stop, plan.risk, plan.ids, status, res)
    _audit("order_" + status.lower(), symbol=sym, setup=key, orders=orders, response=res)
    print(f"  {status}: {res}")
    print("  Check the order in the Webull app. The stop and take profit are attached to the entry.")
    return 0 if status == "SENT" else 1


def cmd_web(args: argparse.Namespace) -> int:
    from .web import serve

    serve(_cfg(args), args.port, not args.no_browser)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from . import backtest as bt
    from .cli import load_env
    from .providers.alpaca import AlpacaData
    from .sessions import Calendar

    cfg = _cfg(args)
    load_env()
    pairs = bt.read_list(args.list)
    if args.ticker:
        pairs = [(d, s) for d, s in pairs if s in {t.upper() for t in args.ticker}]
    if not pairs:
        print("No date,ticker rows found. The file needs a header line: date,ticker")
        return 2
    data = AlpacaData(os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", ""),
                      feed=args.feed, base_url=cfg.data.alpaca_data_url, trading_url=cfg.data.alpaca_trading_url)
    first, last = min(d for d, _ in pairs), max(d for d, _ in pairs)
    try:
        rows = data.calendar(datetime.combine(first - timedelta(days=14), time(0), UTC),
                             datetime.combine(last + timedelta(days=1), time(0), UTC))
        calendar = Calendar.from_alpaca(rows)
    except Exception as exc:
        print(f"Could not load the exchange calendar ({type(exc).__name__}: {exc}). Check your Alpaca keys.")
        return 2
    if args.filings == "auto":
        ua = os.environ.get("SEC_USER_AGENT", "")
        if not ua:
            print("SEC_USER_AGENT is not set, so filings cannot be checked and every entry would be blocked.\n"
                  "Add it to .env, or rerun with --filings clear to ASSUME no dilution/reverse split (less strict).")
            return 2
        from .providers.edgar import Edgar
        edgar = Edgar(ua)

        def filings(sym: str, d: date) -> str:
            try:
                return bt.filings_as_of(edgar, sym, d, cfg.check.issuance_lookback_days)
            except Exception:
                return "unknown"
    else:
        def filings(sym: str, d: date) -> str:
            return "clear"
    print(f"Backtesting {len(pairs)} ticker-days on the {args.feed.upper()} feed "
          f"({'filings from SEC EDGAR' if args.filings == 'auto' else 'filings ASSUMED clear'}; halts not checked)...")
    days = bt.run(pairs, data, calendar, cfg.check, filings,
                  sizes_in_shares=args.feed == "sip" or cfg.data.iex_quote_size_unit == "shares")
    print()
    print(bt.summarize(days))
    out = bt.write_csv(days, Path(args.out))
    print(f"\nSaved {out / 'trades.csv'} and {out / 'days.csv'}")
    return 0


def register(sub: Any) -> None:
    p = sub.add_parser("check", help="15m wick-reclaim check for tickers you picked (read-only, logs to the paper ledger)")
    p.add_argument("tickers", nargs="+")
    p.add_argument("--config")
    p.add_argument("--session", choices=SESSIONS, help="default: the session the check time falls in")
    p.add_argument("--halt", choices=("trading", "halted", "unknown"), default="unknown",
                   help="halt status you verified (default unknown, which blocks entries)")
    p.add_argument("--filings", choices=("auto", "clear", "dilution", "reverse_split", "unknown"), default="auto",
                   help="auto = check SEC EDGAR + headlines (needs SEC_USER_AGENT)")
    p.add_argument("--source", default="manual screener", help="where the ticker came from, e.g. 'Webull scanner'")
    p.add_argument("--as-of", help="check as of a past time (replay; excluded from results)")
    p.add_argument("--no-ledger", action="store_true", help="print only, do not write the ledger")
    _add_quote_args(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("trade", help="assess one ticker, give a verdict, and offer a Webull order with TP and SL")
    p.add_argument("ticker")
    p.add_argument("--config")
    p.add_argument("--halt", choices=("trading", "halted", "unknown"), default="unknown",
                   help="confirm in Webull that it is trading (default unknown blocks the order)")
    p.add_argument("--filings", choices=("auto", "clear", "dilution", "reverse_split", "unknown"), default="auto",
                   help="auto = check SEC EDGAR + headlines (needs SEC_USER_AGENT)")
    p.add_argument("--source", default="Webull scanner")
    p.add_argument("--quote", help='override the Webull quote: "BID ASK BIDSIZE ASKSIZE"')
    p.add_argument("--quote-time")
    p.add_argument("--venue")
    p.set_defaults(func=cmd_trade)

    p = sub.add_parser("backtest", help="replay the 15m rules with historical quotes over a date,ticker list")
    p.add_argument("list", help="CSV with a header line: date,ticker (date as YYYY-MM-DD)")
    p.add_argument("--config")
    p.add_argument("--ticker", action="append", help="only this ticker (repeatable)")
    p.add_argument("--feed", choices=("sip", "iex"), default="sip",
                   help="sip = all exchanges (free once 15+ minutes old); iex = one venue only")
    p.add_argument("--filings", choices=("auto", "clear"), default="auto",
                   help="auto = SEC EDGAR as of each day (needs SEC_USER_AGENT); clear = assume no red flags")
    p.add_argument("--out", default="data/backtest")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser("web", help="open the local dashboard in your browser (this computer only)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--config")
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("exit-check", help="grade open provisional paper positions against a fresh quote")
    p.add_argument("--symbol")
    p.add_argument("--config")
    _add_quote_args(p)
    p.set_defaults(func=cmd_exit_check)

    p = sub.add_parser("review", help="after the close: grade today's watch rows from the tape (not trades)")
    p.add_argument("--date", help="YYYY-MM-DD (US/Eastern trade date), default today")
    p.add_argument("--config")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("ledger", help="show recent checks and modeled positions")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--config")
    p.set_defaults(func=cmd_ledger)

    p = sub.add_parser("report", help="per-arm evaluation report from the paper ledger")
    p.add_argument("--replay", action="store_true", help="report replay rows instead (never mixed)")
    p.add_argument("--config")
    p.set_defaults(func=cmd_report)
