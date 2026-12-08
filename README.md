# ApexTrader

ApexTrader is a Python starter implementation for a Binance USDⓈ-M Futures **Demo-only** trading bot. It watches BTCUSDT, ETHUSDT and SOLUSDT, calculates a hybrid 1h-trend / 15m-breakout strategy, applies deterministic risk checks, records events, and exposes a read-only web dashboard plus an allow-listed Telegram controller.

> Safety: order execution is disabled by default. This project deliberately rejects non-Demo Binance REST/WebSocket endpoints. Do not treat backtest or Demo results as evidence of future profitability. Futures trading is high risk.

## v0.1.0 implementation

- Binance Futures Demo REST adapter with HMAC SHA-256 signed requests.
- Demo market WebSocket stream helper with reconnect/backoff.
- Kline, mark-price, account, position, order and exchange-filter adapters.
- Hybrid strategy: 1h EMA50/EMA200 trend filter; 15m Donchian-20 breakout; RSI14 and volume-SMA20 confirmation; ATR14 stop distance; 2R target.
- Risk gate: 0.25% risk/trade, conservative reserved risk per open position, daily/weekly realized PnL + unrealized PnL checks, drawdown, initial-margin balance, position count, spread, symbol/portfolio notional caps and exchange lot filters.
- Demo market entry + conditional Algo Service stop/target adapter; no blind retries after uncertain order outcomes; protective-order failure triggers a reduce-only emergency-close attempt and critical log.
- SQLite event/state store, FastAPI read-only dashboard, allow-listed Telegram commands.
- Pytest unit tests.

## Important v1 limitations

This is an MVP foundation, not a production-ready unattended trading system. Before enabling Demo orders, complete and validate: (1) realized/unrealized PnL and funding-fee ledger for daily/weekly risk locks; (2) robust fill reconciliation and partial-fill handling; (3) continuous position / protective Algo order verification; (4) rate-limit/backoff handling; (5) authenticated dashboard controls and operational audit; (6) extensive Binance Demo integration and soak tests. The bot currently records signals and keeps trading disabled by default. Daily/weekly PnL queries are included, but production-grade accounting, pagination and reconciliation still require integration testing. The Dashboard is read-only. Do not expose it publicly without authentication and TLS.

## Requirements and macOS quick start

Requires Python 3.11+ and a Binance Demo API key only if you intentionally enable Demo order execution.

Install:

    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install --upgrade pip
    pip install -e '.[dev]'
    cp .env.example .env
    pytest -q
    uvicorn app.main:app --reload

Open http://127.0.0.1:8000. API status: http://127.0.0.1:8000/api/status. API docs: http://127.0.0.1:8000/api/docs.

With default configuration, the app scans market data and records signals but does not submit orders. API credentials are not required for public market-data scanning. Telegram is optional.

## Demo order gate

Only consider enabling this after reviewing the code and completing the integration checklist above. Use a Demo API key, never a Live key.

Set these values in .env:

    TRADING_ENABLED=true
    DEMO_ORDER_ACKNOWLEDGED=true
    BINANCE_API_KEY=your_demo_key
    BINANCE_API_SECRET=your_demo_secret

The settings validator requires both explicit flags and credentials. The REST and WebSocket endpoints are hard-pinned to demo-fapi.binance.com and demo-fstream.binance.com; attempts to configure production hosts are rejected. This is a code-level safety guard, not a substitute for verifying the account and API key in the Binance Demo portal.

API key permissions: read and USDⓈ-M Futures trade only as required; disable withdrawals and use IP restrictions.

## Telegram

Set TELEGRAM_BOT_TOKEN and a comma-separated TELEGRAM_ALLOWED_USER_IDS. Supported commands: /status, /pause, /resume, /kill. /kill blocks new entries; it does not cancel protective orders or automatically flatten positions. Telegram is optional.

## Strategy defaults

- Trend timeframe: 1h; EMA50 and EMA200 alignment and slope.
- Entry timeframe: 15m; close beyond the previous 20-candle Donchian high/low.
- Confirmation: RSI14 range (long 52–68, short 32–48) and volume > 1.2 × SMA20.
- Stop: 1.5 × ATR14; reject if stop distance exceeds 2.5% of reference price.
- Target: 2R.
- Uses completed candles only.

These are research defaults, not a recommendation or a proven profitable system. Backtest with fees, funding, slippage and out-of-sample data before Demo evaluation.

## Docker

    cp .env.example .env
    # Review .env; leave order execution disabled.
    docker compose up --build -d

The dashboard binds to 127.0.0.1:8000 in Compose. Put it behind an authenticated reverse proxy/VPN before remote access.

## Exchange API notes

- USDⓈ-M Futures Demo REST: https://demo-fapi.binance.com
- USDⓈ-M Futures Demo market streams: wss://demo-fstream.binance.com
- Conditional protection orders are routed through the USDⓈ-M Algo Order API, POST /fapi/v1/algoOrder. Verify request parameters and behavior against current Binance docs and Demo before enabling any execution.

Official references: [USDⓈ-M Futures API](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/Introduction), [Binance Demo Trading](https://demo.binance.com/), [Futures WebSocket Market Streams](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams).
