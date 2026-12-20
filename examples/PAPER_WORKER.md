# Wick-fill paper worker

**Status:** Local implementation and offline tests. Nothing is deployed. No orders have been sent. This change does not use the repo's Webull `trade` command and cannot send to Alpaca live. Do not enable that Webull command for this project.

## What was already there

- `wickfill/setup15.py` and `checkrun.py`: the current closed 15-minute strategy gates, strict later reclaim, base-low stop, chart and ask checks, $300 cash / $30 modeled-risk sizing, and three research arms. The `engine.py` 5-minute strategy has different rules; it is not called.
- `wickfill/sessions.py`, `ledger.py` and `exits.py`: exchange calendar, modeled research entries and exits. The worker layers extra timestamp, cutoff, input-universe and quote/source checks and stores its evidence next to, not inside, the existing comparison.
- `wickfill/cli_check.py`, `trading.py` and `broker_webull.py`: the repo contains a separate live Webull route despite an outdated README section saying no order placement exists. This patch does not import it or change it.
- `wickfill/providers/alpaca.py`: bars/quotes and calendar, not a full scanner, timestamped feed archive, live halt proof or an order client. The existing quote helper does not normalize feed-specific size units. The new worker does not assume they are shares or guess a multiplier.

## Reproduce on a local copy

Apply `wick-fill-paper-worker.patch` to your local checkout at `0673f61b38737c5665dd4d59c03b0cd988e7ac62`, using `git apply --check` first. Nothing needs to be pushed. Use Python 3.11+ on macOS or Linux.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -q
python -m wickfill.paper_worker --snapshot examples/paper_fixture.json \
  --calendar-file examples/paper_calendar.json --fixture-as-of 2026-03-10T14:30:15Z \
  --data data/paper-offline
```

`data/paper-offline/fixture/comparison.jsonl` shows the synthetic decision. The candle closed at $1.20, with $1.13 stop and $1.35 target, or about 2.14R. At the $1.20 ask, 250 displayed shares support a modeled provisional entry. 249 shown fails the size check; a $1.23 ask leaves 1.20R and also fails. None are execution receipts or profit. `tests/test_check.py` holds the original A–F cases; `tests/test_paper_worker.py` tests the bridge, future revisions and candles, quote proof, clock boundaries, no retry on unknown submit, and independent output.

## Point-in-time feed contract

`examples/paper_fixture.json` documents the shape. A trusted local producer must atomically replace one JSON file on new observations: `published_at`, `candidates` and `market` keyed by exact ticker. Keep candidate / chart / quote / halt / filings providers and their real collection times. Timestamps include UTC offset. `change` is a fraction (`.15` = 15%). The bridge expects canonical US exchange names and documented share units. It uses the Webull regular list and Yahoo secondary filters from the frozen brief, only from dated rows. Do not tag a substitute source as Webull or Yahoo. A fresh premarket discovery feed is not available in the existing scan setup; stale seed rows don't qualify. Publish authenticated source data through a private path, not a public URL or AI-written snapshot. The fixture shows format, not a data collector.

`bars` are versioned 15-minute OHLCV objects, keyed by symbol and candle start, with actual first-observed time for that version. Include the actual previous regular close bar; the worker will not substitute a stale bar. Quotes need exact ticker, share counts on both sides, venue, feed/source, event timestamp, and local capture time. A quote captured later cannot stand in for an earlier one. `status` needs a matched symbol, timestamp and actual source, including fresh halt and recent filings checks; assets tagged `tradable` and the presence of a quote do not certify halt status. Leave news unverified if unsubstantiated. Archive exact payloads; never put credentials in the JSON.

### Schedule and evidence

- Intended shadow worker window on ordinary sessions: 3:00 a.m.–7:00 p.m. CT, separated into premarket, regular (8:30 a.m.–3:00 p.m. CT) and after-hours. Exchange holidays and regular early closes come from the calendar. Reconcile unusual extended-hours venue schedules before operational use. A date without a validated trading session fails closed.
- Evaluate on a new eligible input packet; reading a local file on a timer is not permission to poll Webull or Cboe faster. For a shadow runner, first configure the actual source pipeline and the approved host. Then run `python -m wickfill.paper_worker --snapshot /approved/path/current.json --every-seconds 15`. With no `--calendar-file`, the program fetches the verified calendar from the **paper** endpoint using the paper keys, once per day during normal operation. A calendar export is allowed only in shadow mode. No scheduler or host has been installed.
- `comparison.jsonl` records frozen rule version, event/opportunity IDs, source times, chart prefix, levels, quote and three arm decisions. `comparison.sqlite` is the worker's isolated state. After-hours rows are watch-only; the frozen study exits by the regular close. Broker receipts live only in `broker-paper.jsonl`. Do not import them into the original frozen journal or count them as quote-supported round trips. Fee verification and a full after-cost report are intentionally left unverified until there is a dated, applicable fee schedule and supported legs. A quote snapshot is not proof of a fill.

### Alpaca PAPER authentication and pilot

`python -m wickfill.paper_worker --check-account` is a read-only check. Assign the paper key ID and secret through an approved secret store as `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET`; never paste keys in chat, commits, shell history, logs, or the snapshot. The trading hostname is hardcoded to `https://paper-api.alpaca.markets`, and redirects are refused. The check does not place an order. Do not set a live key.

The broker pilot is **off**, has mock tests only, and is not ready for unattended deployment. It requires a dedicated otherwise-empty paper account pinned by UUID, a continuous supervised runner, exchange calendar validation, a working data bridge, and a separately enabled paper-only pilot. It is regular-hours only: one conservative baseline attempt per day, a limit entry at the qualifying quote with bracket stop/target, no entry in the last 15 minutes, and a cutoff reconciliation/cancel/flatten process starting 10 minutes before the regular close. `KILL_SWITCH` in the `shadow` data directory prevents new paper entries and attempts to wind down owned positions if online. Network outage, partial fills, halts and order races can leave a paper position open; verify in the paper dashboard and do not assume the kill file works when the host is down. Test the entire order, quiescence and cutoff path in the dedicated paper account under supervision before leaving it running. The explicit pilot switch uses the authenticated broker API multiple times per cycle; agree to the cadence and service limits first, then stop on access errors or throttling. No such polling is active now.

Alpaca supports only eligible limit orders in extended sessions and does not support extended-hours brackets. Do not treat a regular bracket as protecting premarket or after-hours orders. A free Alpaca paper account can provide IEX real-time market data, not a consolidated small-cap scanner. Its paper simulator does not check displayed NBBO size. This is why the broker returns and quote-evidence arms stay separate.

Official sources: [Paper Trading](https://docs.alpaca.markets/us/docs/paper-trading), [Market Data](https://docs.alpaca.markets/us/docs/about-market-data-api), [Equity Orders](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [Calendar](https://docs.alpaca.markets/us/reference/legacycalendar), [Stock mover endpoint](https://docs.alpaca.markets/us/reference/movers-1), [Quote size units](https://docs.alpaca.markets/us/changelog/marketdata-bid-and-ask-size-display-change).

## Live input feed (`paper_feed`)

`python -m wickfill.paper_feed --every-seconds 15` writes `data/paper-feed/current.json` in the snapshot
format above and replaces the file atomically. Each source is labelled:

| Field | Source | Notes |
|---|---|---|
| candidates | Your Webull scanner | You enroll a ticker in the dashboard Live tab with the price, % change and volume Webull shows. Only these rows are tagged `Webull`. Rows from a previous day are dropped. |
| exchange | Alpaca `/v2/assets` (read-only, paper host) | OTC and unmapped venues stay `UNVERIFIED`, so the pool rejects them. |
| bars | Alpaca 15Min | Each OHLCV version keeps the time the feed first saw it. Bars are refetched when a new candle closes. |
| quote | Alpaca latest quote | `size_unit` is `shares` only on the SIP feed, which Alpaca documents as shares since 2025-11-03. IEX is `unknown` unless `data.iex_quote_size_unit` is set to `shares` after you verify it, so the worker rejects IEX quotes by default. |
| halt | Nasdaq Trader trade-halt RSS | A halt today with no resumption trade time counts as halted. If the feed is down, the value is `unknown`. |
| filings | SEC EDGAR | `dilution` or `reverse_split` from 424B*, 8-K 3.02 or 8-K 5.03 in the last 30 days. Lookup failure gives `unknown`. |

On Alpaca's free plan the worker logs setups but does not reach a provisional entry, because the IEX quote unit
is undocumented. Getting entries needs either real-time SIP (a paid plan) or a verified IEX unit.

Run on a supervised trading day (two terminals, Mac):

```sh
python -m wickfill.paper_feed --every-seconds 15
python -m wickfill.paper_worker --snapshot data/paper-feed/current.json --every-seconds 15
```

Shadow only. Add the pilot flags only during the rehearsal described above.
