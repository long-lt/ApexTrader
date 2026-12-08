# ApexTrader

ApexTrader is a Python USDⓈ-M Futures **Demo-only** trading and research application. It watches BTCUSDT, ETHUSDT and SOLUSDT, keeps the existing 1h-trend / 15m-breakout Hybrid strategy, applies layered risk gates, persists an order/position ledger, and exposes a read-only dashboard plus an allow-listed Telegram controller.

> **Safety:** order execution is disabled by default. REST and WebSocket hosts are pinned to Binance Futures Demo; production hosts are rejected. No Live trading adapter or withdrawal functionality is included. Backtest and Demo results are not evidence of future profitability.

## v0.2 Quant & Risk integration

- **Execution lifecycle:** durable order states, explicit UNKNOWN outcomes, client-order-ID lookup after timeouts, cancellation and reconciliation of partial market fills, and no blind resubmission.
- **Ambiguous Binance responses:** network timeouts, HTTP 408, ambiguous HTTP 5xx responses and Futures error codes -1000/-1001/-1006/-1007 are treated as UNKNOWN. The bot queries the client order ID or client Algo ID; it never sends a duplicate order. Explicit 503 "Service Unavailable" and system-level throttling rejections are not confused with unknown execution results.
- **Position protection:** stop and take-profit levels are recalculated from the actual average fill and rounded to exchange tick size. If protection placement fails or is ambiguous, the bot looks up the Algo client IDs, attempts cleanup, tries a reduce-only emergency close and verifies the exchange position before recording the outcome.
- **Recovery and audit:** SQLite stores orders, fills, protected positions, client IDs and exchange Algo IDs. Actual fills are fetched from the account trade list after the entry has been protected. Periodic reconciliation compares local positions with Binance Demo and verifies both protection orders. Untracked or mismatched positions and missing protection fail closed.
- **Perpetual risk:** parses Binance maintenance-margin/leverage brackets, checks the bracket's maximum leverage, estimates isolated liquidation price, checks the stop-to-liquidation buffer and monitors isolated/cross maintenance-margin health.
- **Income ledger:** paginates Binance income history rather than silently using only the first 1,000 rows. It refuses to use a partial ledger when the pagination safety limit is reached.
- **Crypto derivatives intelligence:** fetches current mark/index basis, funding rate, next funding time, current open interest and recent 15-minute OI history. Funding history can be paginated into the backtest data pipeline; the dashboard shows the latest snapshots. These are research metrics only and do not change strategy signals or risk thresholds.
- **Research:** deterministic OHLC backtesting with next-bar entries, fee and slippage assumptions, funding cashflows, maintenance-margin liquidation estimates and standard performance metrics; chronological walk-forward folds keep each test window later than its training window.
- **Existing strategy preserved:** 1h EMA50/EMA200 trend filter; 15m Donchian-20 breakout; RSI14 and volume-SMA20 confirmation; ATR14 stop; 2R target. No strategy threshold was changed as part of the infrastructure integration.

The research backtester is a single-position simulation and resolves same-candle stop/target ambiguity conservatively (stop first). Its liquidation estimate is an approximation based on maintenance brackets; it does not reproduce all exchange liquidation, fee, funding, insurance-fund or account-level behavior. Use the account-specific bracket response and Demo integration tests before relying on the estimate.

## Current validation boundary

Automated tests use local fixtures and mocked HTTP responses. They do **not** submit orders to Binance Demo. Before enabling even Demo execution, complete a supervised Demo integration and soak-test cycle covering partial fills, Algo protection behavior, restart recovery, funding history, rate limits, websocket interruption and emergency-close behavior. Keep `TRADING_ENABLED=false` and `DEMO_ORDER_ACKNOWLEDGED=false` until those gates are passed.

The dashboard remains read-only and has no authentication layer. Do not expose it publicly; keep it bound to localhost or place it behind an authenticated VPN/reverse proxy with TLS. Telegram supports `/status`, `/pause`, `/resume` and `/kill`; `/kill` blocks new entries and does not automatically flatten an existing position.

## Requirements and macOS quick start

Requires Python 3.11+. A Binance Demo API key is only required when intentionally enabling Demo order execution.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e '.[dev]'
cp .env.example .env
pytest -q
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. API status: http://127.0.0.1:8000/api/status. API docs: http://127.0.0.1:8000/api/docs.

With default configuration, the app scans public market data and records signals but does not submit orders. API credentials are not required for public market-data scanning. Telegram is optional.

## Demo order gate

Only consider enabling this after reviewing the code and completing the integration checklist above. Use a Binance Demo API key, never a Live key.

Set these values in `.env`:

```dotenv
TRADING_ENABLED=true
DEMO_ORDER_ACKNOWLEDGED=true
BINANCE_API_KEY=your_demo_key
BINANCE_API_SECRET=your_demo_secret
```

The settings validator requires both explicit flags and credentials. REST and WebSocket endpoints are hard-pinned to `https://demo-fapi.binance.com` and `wss://demo-fstream.binance.com`; attempts to configure production hosts are rejected. This is a code-level safety guard, not a substitute for verifying the account and API key in the Binance Demo portal.

API key permissions: read and USDⓈ-M Futures trade only as required; disable withdrawals and use IP restrictions.

## Telegram

Set `TELEGRAM_BOT_TOKEN` and a comma-separated `TELEGRAM_ALLOWED_USER_IDS`. Supported commands: `/status`, `/pause`, `/resume`, `/kill`. Telegram is optional.

## Strategy defaults

- Trend timeframe: 1h; EMA50 and EMA200 alignment and slope.
- Entry timeframe: 15m; close beyond the previous 20-candle Donchian high/low.
- Confirmation: RSI14 range (long 52–68, short 32–48) and volume > 1.2 × SMA20.
- Stop: 1.5 × ATR14; reject if stop distance exceeds 2.5% of reference price.
- Target: 2R.
- Uses completed candles only.

These are research defaults, not a recommendation or a proven profitable system. Validate with fees, funding, slippage and out-of-sample data before Demo evaluation.

## Docker

```bash
cp .env.example .env
# Review .env; leave order execution disabled.
docker compose up --build -d
```

Compose binds the dashboard to `127.0.0.1:8000`. Do not publish it directly to the public internet.

## Exchange API notes

- USDⓈ-M Futures Demo REST: https://demo-fapi.binance.com
- USDⓈ-M Futures Demo market streams: wss://demo-fstream.binance.com
- Conditional protection orders: `POST /fapi/v1/algoOrder`
- Current conditional orders: `GET /fapi/v1/openAlgoOrders`
- Query a conditional order: `GET /fapi/v1/algoOrder`
- Symbol maintenance brackets: `GET /fapi/v1/leverageBracket`
- Account trade fills: `GET /fapi/v1/userTrades`
- Account income history: `GET /fapi/v1/income`
- Mark/index/funding snapshot: `GET /fapi/v1/premiumIndex`
- Current open interest: `GET /fapi/v1/openInterest`
- Open-interest history: `GET /futures/data/openInterestHist` (latest month)
- Funding-rate history: `GET /fapi/v1/fundingRate`

Official references: [USDⓈ-M Futures API](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/Introduction), [Binance Demo Trading](https://demo.binance.com/), [Futures WebSocket Market Streams](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams).
