# Bitunix Futures Trading Agent

A runnable, async Python agent for Bitunix USDT-margined perpetual futures. It
combines a REST polling signal loop with a WebSocket monitor and defaults to a
safe dry run.

Everything the code sends is based on the official Bitunix Futures API
reference (`https://fapi.bitunix.com`) as captured in the
`bitunix-official-docs` skill. No parameter names, enum values or WebSocket
topics are invented.

> **Risk warning.** Futures with maximum leverage can lose the whole margin
> very quickly. This is engineering sample code, not financial advice. Run it in
> paper or dry-run mode first, then on a demo account, then with money you can
> afford to lose.

---

## 1. What it does

```
                   +---------------------------+
                   |  symbol_scanner (REST)    |
                   |  balance x 96% x max lev  |
                   +-------------+-------------+
                                 |
                                 v
+----------------+     +-------------------+     +------------------+
| strategy (REST)|---->| executor (REST)   |---->| trades.jsonl     |
| 15m/5m + depth |     | isolation, max   |     | Win/Loss events  |
+----------------+     | leverage, TP/SL  |     +------------------+
                       +---------+---------+
                                 ^
                                 |
                   +-------------+-------------+
                   | bitunix_ws (private)      |
                   | balance/position/order/   |
                   | tpsl + public kline/depth |
                   +---------------------------+
```

- **Symbol scanner** ranks every USDT contract you can afford, using
  `available * 0.96 * max_leverage` and the exchange minimums.
- **Strategy** requires spread/liquidity, 15m EMA + VWAP trend, 5m reclaim with
  volume, and a stop that is wider than noise but safely inside liquidation.
- **Executor** enforces one position at a time, sets `ISOLATION`, sets the
  symbol's verified maximum leverage, sizes with ~96% of balance, and attaches
  TP/SL.
- **WebSocket monitor** keeps balance/positions/orders/TP-SL live, reconnects
  with exponential backoff, and reconciles through REST after reconnect.
- **DRY_RUN** logs the exact signed `PLACE_ORDER` body without sending it.

---

## 2. Endpoint & WebSocket checklist (verified)

### REST endpoints used

| Purpose | Method | Path | Module |
|---|---|---|---|
| Trading pair specs (max leverage, min qty, precision) | `GET` | `/api/v1/futures/market/trading_pairs` | `symbol_scanner.py` |
| Tickers / last price | `GET` | `/api/v1/futures/market/tickers` | `symbol_scanner.py` |
| Order book depth (`limit=1/5/15/50/max`) | `GET` | `/api/v1/futures/market/depth` | `strategy.py` |
| Klines (`interval=5m/15m`, `type=LAST_PRICE`) | `GET` | `/api/v1/futures/market/kline` | `strategy.py` |
| Single account / available balance | `GET` | `/api/v1/futures/account` | `symbol_scanner.py`, `executor.py` |
| Margin mode switch | `POST` | `/api/v1/futures/account/change_margin_mode` | `executor.py` |
| Leverage switch | `POST` | `/api/v1/futures/account/change_leverage` | `executor.py` |
| Current leverage & margin mode | `GET` | `/api/v1/futures/account/get_leverage_margin_mode` | `executor.py` |
| Pending positions | `GET` | `/api/v1/futures/position/get_pending_positions` | `executor.py` |
| Position risk tiers | `GET` | `/api/v1/futures/position/get_position_tiers` | `symbol_scanner.py` |
| Pending orders | `GET` | `/api/v1/futures/trade/get_pending_orders` | `executor.py` |
| Place order (with attached TP/SL) | `POST` | `/api/v1/futures/trade/place_order` | `executor.py` |
| Flash close position | `POST` | `/api/v1/futures/trade/flash_close_position` | `executor.py` |
| Position TP/SL order | `POST` | `/api/v1/futures/tpsl/position/place_order` | `bitunix_rest.py` |
| Pending TP/SL orders | `GET` | `/api/v1/futures/tpsl/get_pending_orders` | `bitunix_rest.py` |

All private REST calls carry the four documented headers: `api-key`, `nonce`,
`timestamp` (milliseconds) and `sign`.

### WebSocket channels subscribed

| Channel `ch` | Socket | Payload use |
|---|---|---|
| `balance` | private | available balance updates |
| `position` | private | position open/update/close, realized PnL |
| `order` | private | entry order lifecycle |
| `tpsl` | private | TP/SL trigger status |
| `depth_book5` | public | live top-of-book for the active symbol |
| `market_kline_5min` | public | live 5m candle for the active symbol |
| `market_kline_15min` | public | live 15m candle for the active symbol |

Sockets: `wss://fapi.bitunix.com/public/` and
`wss://fapi.bitunix.com/private/`. Private login uses the WebSocket-specific
signature with a **seconds** timestamp. Keepalive is
`{"op":"ping","ping":<seconds>}`.

---

## 3. Install

```bash
cd bitunix-futures-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Python 3.10+ is required (3.12 was used for development).

---

## 4. Run with a 0.09 USDT paper balance (no keys)

`PAPER_BALANCE=0.09` is the default. With no API keys the bot uses live public
market data but never touches the private account.

```bash
# .env: leave BITUNIX_API_KEY and BITUNIX_SECRET_KEY empty
python main.py --scan-only     # ranked symbol report, then exit
python main.py --scan-only --top 20   # compact report for a phone/Termux
python main.py --once         # one scan + strategy pass
python main.py --minutes 10   # run 10 minutes with public WebSocket

# More permissive entry gates (more signals, more risk):
python main.py --profile balanced
python main.py --profile aggressive --top 5
```

Profiles only change entry filters; they never change `DRY_RUN`:

| Profile | Max spread | Volume mult | Prior EMA cross | Symbols/cycle |
|---|---:|---:|---|---:|
| `conservative` | 8 bps | 1.2x | required | 8 |
| `balanced` | 12 bps | 1.0x | required | 30 |
| `aggressive` | 20 bps | 0.8x | not required | 50 |

Individual flags `--max-spread-bps`, `--max-symbols` and `--no-prior-cross`
override the profile. Wider spreads mean paying more on entry; TP/SL are
rounded away from entry so tick rounding does not shrink the intended R:R.
```

The report shows, per eligible symbol: price, max leverage, exchange minimum
quantity, the exact rounded order quantity, notional, tier and maintenance
margin rate. `--top N` limits the rows (use `--top 0` for all); the full report
is printed once at startup, not on every refresh.

Every strategy cycle also logs the balance it used, its source
(`paper`/`live`), `MAX_SPREAD_BPS`, and a gate summary such as
`trend_trigger=5, spread=3`. That makes a `HOLD` line self-explanatory.

At `0.09 USDT`, notional is small (`0.09 * 0.96 * leverage`). Some symbols
will be excluded by their minimum trade volume. The ones shown are the ones whose
documented minimums fit. The exchange can still reject an order with `30016`
(minimum notional) or `30017` (minimum quantity); the executor logs every
rejection to `trades.jsonl`.

> In paper mode position tiers are private and cannot be read. The scanner
> assumes a conservative 1% maintenance margin rate and says so in the report.
> With API keys it reads the real tiers.

---

## 5. Dry run with real account data (keys, no orders)

```bash
# .env
BITUNIX_API_KEY=...
BITUNIX_SECRET_KEY=...
DRY_RUN=true
PAPER_BALANCE=0.09   # ignored when keys are present
```

```bash
python main.py --scan-only
python main.py --once
```

This reads the real available balance, real position tiers, private WebSocket
channels, and logs the exact signed order payload (signature truncated in the
preview):

```json
{
  "method": "POST",
  "path": "/api/v1/futures/trade/place_order",
  "query": "",
  "body": "{\"symbol\":\"BTCUSDT\",\"qty\":\"0.0001\",\"side\":\"BUY\",\"tradeSide\":\"OPEN\",\"orderType\":\"MARKET\",\"clientId\":\"bxa...\",\"tpPrice\":\"...\",\"tpStopType\":\"MARK_PRICE\",\"tpOrderType\":\"MARKET\",\"slPrice\":\"...\",\"slStopType\":\"MARK_PRICE\",\"slOrderType\":\"MARKET\"}",
  "headers": {"api-key": "abcd...wxyz", "nonce": "...", "timestamp": "...", "sign": "0123456789ab..."}
}
```

No `place_order`, `change_leverage` or `change_margin_mode` request is sent
while `DRY_RUN=true`.

---

## 6. Demo trading

The official Bitunix demo code is here:

<https://github.com/qezawat-a/open-api/tree/main/Demo/Python>

Use it to compare request/response shapes and signing against this client.
If your Bitunix demo account issues API keys, put them in `.env` and keep
`DRY_RUN=true` first. The REST base URL in this project is the documented
`https://fapi.bitunix.com`; change `BITUNIX_REST_URL` only if Bitunix's demo
documentation gives you a different demo host. Do not guess a demo URL.

---

## 7. Live mode

Only after dry run and demo both look right:

```bash
# .env
DRY_RUN=false
MARGIN_MODE=ISOLATION
LEVERAGE_CAP=0          # 0 = symbol's verified maximum
MAX_SYMBOLS_PER_CYCLE=8
```

```bash
python main.py
```

Before each entry the executor:

1. refuses if any position or pending order exists,
2. reads/changes margin mode to `ISOLATION`,
3. reads/changes leverage to the symbol/tier maximum,
4. sizes `available * 0.96 * leverage / price`, floored to the quantity step,
5. submits a `MARKET` order with `tpPrice` / `slPrice` attached.

Stop with `Ctrl+C`; the sockets and HTTP client are closed cleanly.

---

## 8. Strategy gates (why it stays flat)

A symbol only produces `LONG`/`SHORT` when all of these pass:

| Gate | Rule |
|---|---|
| Spread | `(ask - bid) / mid * 10000 <= MAX_SPREAD_BPS` (default 8) |
| Liquidity | `min(bid*bid_qty, ask*ask_qty) >= MIN_TOP_BOOK_USDT` |
| 15m trend | EMA(20) vs EMA(50) aligned, close on the same side of 15m VWAP |
| 5m trigger | close reclaims EMA(20) in the trend direction, breaks the prior candle extreme, volume > 1.2x average |
| Stop floor | `max(ATR(14)*1.2, entry*0.25%)`, capped at `entry*3%` |
| Liquidation guard | stop distance `< 45%` of `1/leverage - maintenance_margin - 2*taker_fee` |

If the stop cannot fit safely inside the liquidation distance, the signal is
`HOLD`. With maximum leverage on a low-notional tier this often happens, which
is intentional: the bot does not take a trade that a normal candle would
liquidate.

Take-profit distance is:

```text
tp_distance = max(2R, entry × (2×taker_fee + spread + MIN_TP_NET_ROI / leverage))
```

So a tiny stop cannot produce a tiny TP that the fees would eat. The default
`MIN_TP_NET_ROI=0.10` targets at least 10% net ROI on margin, and the TP is
always rounded away from entry.

---

## 9. Project layout

```
bitunix-futures-agent/
├── config.py            # env config, safe defaults, DRY_RUN
├── bitunix_rest.py      # signing, REST client, endpoint constants
├── bitunix_ws.py        # login, ping/pong, subscriptions, backoff
├── symbol_scanner.py    # specs, tiers, affordability ranking
├── strategy.py          # candles, EMA/ATR/VWAP, signal gates
├── executor.py          # state, single-position guard, sizing, orders
├── dashboard.py         # FastAPI status page for the Vercel-only deployment
├── main.py              # asyncio orchestration + CLI (also exposes `app` for Vercel)
├── requirements.txt
├── .env.example
├── .github/workflows/deploy.yml  # manual tag + release workflow
└── tests/
    ├── test_core.py             # signing, sizing, indicators, dry-run execution
    └── test_dashboard.py        # Vercel ASGI entrypoint + dashboard API
```

Run the tests:

```bash
python -m unittest discover -s tests -v
```

---

## 10. Notes on exact API semantics

- **Margin enum:** the official docs use `ISOLATION`, not `ISOLATED`. The
  request in this project sends `ISOLATION`; the task wording "ISOLATED" is
  normalized to the documented value.
- **Quantity/price precision:** `Get Trading Pairs` exposes `basePrecision`
  ("Max precision of opening amount") and `quotePrecision` ("Max precision of
  order price"). The scanner derives the quantity step and price tick as
  `10^-precision` and always rounds quantity **down**.
- **Minimum order:** the documented field is `minTradeVolume` in base currency.
  There is no separate documented minimum-notional parameter, so the bot checks
  `qty >= minTradeVolume` and lets the exchange enforce any extra notional rule
  (`30016`/`30017`).
- **Position tiers:** read live from
  `/api/v1/futures/position/get_position_tiers`; they are never hardcoded. If the
  tier caps leverage below the symbol maximum, sizing is recomputed with the
  lower effective leverage.
- **TP/SL:** attached to the entry order through the documented `tpPrice`,
  `tpStopType`, `tpOrderType`, `slPrice`, `slStopType`, `slOrderType` fields.
  `tpStopType`/`slStopType` default to `MARK_PRICE`; trigger orders are
  `MARKET`.
- **WebSocket pong:** the documented reply is a pong, but the live gateway also
  sends `{"op":"ping","pong":...}`. The client treats both as a heartbeat so it
  does not reconnect every 15 seconds.
- **One-way vs hedge:** the client sends `tradeSide: "OPEN"` for entries, which
  is valid in one-way mode and required in hedge mode. It never switches
  position mode.

---

## 11. Manual deploy tagging

`.github/workflows/deploy.yml` is triggered only by hand:

1. GitHub → **Actions** → **Manual Deploy Tag** → **Run workflow**.
2. Choose `patch`, `minor` or `major` (default `patch`).
3. Leave `dry_run` checked to only print the next tag.

The workflow runs the unit tests, reads the latest `v*` tag (starting from
`v0.0.0`), bumps it, creates an annotated tag, pushes it, builds
`bitunix-futures-agent-<tag>.zip`, and creates a GitHub Release with generated
notes. The `concurrency` group prevents two manual deploys from racing for the
same tag number.

---

## 12. Vercel dashboard only

Vercel cannot run the trading engine: serverless functions do not keep the REST
poll loop or the WebSocket connections alive. The repo therefore exposes a
small FastAPI dashboard:

- `dashboard.py` defines the ASGI `app`.
- `main.py` re-exports it, which is what Vercel's Python runtime looks for.

Deploy the repo to Vercel as usual. The previous
`PYTHON_ENTRYPOINT_NOT_FOUND` error is resolved because `main.py` now exposes
`app`, but **Vercel will only serve the dashboard**:

| Route | Purpose |
|---|---|
| `/` | status page |
| `/api/health` | liveness JSON |
| `/api/config` | non-secret runtime config |
| `/api/engine` | optional worker status via `ENGINE_STATUS_URL` |

The dashboard never holds exchange keys and never places orders. Run the
trading worker on a long-lived host (Termux, VPS, Railway, Docker):

```bash
python main.py
```

Optional: if the worker exposes a status URL, set `ENGINE_STATUS_URL` in Vercel
and `/api/engine` will proxy it. Without it the page reports “not connected”.

Run the dashboard locally:

```bash
pip install -r requirements.txt
uvicorn dashboard:app --reload --port 8000
```

---

## 13. Troubleshooting

| Symptom | Check |
|---|---|
| `10007 Sign signature error` | sorted `keyvalue` query, compact JSON body, no URL-encoded values in the signed string |
| `10011 timestamp` | host clock drift; sync NTP |
| `10002 Parameter Error` | a required field is missing or an enum is wrong |
| `20006` on leverage/margin change | cancel open orders first |
| `20002` | position exceeds the tier cap: lower leverage or size |
| `30001` | entry too close to liquidation: wider stop or lower leverage |
| `30016` / `30017` | quantity below exchange minimums |
| private WS silent | `login` before subscribing; timestamp in **seconds** |
| depth/kline WS silent | channel must be `depth_book5` / `market_kline_5min`, not `depth` / `kline` |
