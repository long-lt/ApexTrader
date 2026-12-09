from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import create_api
from app.binance import BinanceFuturesClient
from app.config import get_settings
from app.engine import TradingEngine
from app.storage import Store
from app.telegram_bot import TelegramController

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx/httpcore request logs can include the Telegram bot token embedded in the URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
settings = get_settings()
store = Store(settings.database_path)
client = BinanceFuturesClient(settings)
engine = TradingEngine(settings, client, store)
telegram = TelegramController(settings, store, engine.entry_lock)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.trading_enabled:
        logging.getLogger(__name__).warning("Demo order execution has been explicitly enabled")
    engine_task = asyncio.create_task(engine.run_forever(), name="trading-engine")
    telegram_task = None
    if settings.telegram_bot_token.get_secret_value() and settings.telegram_user_ids:
        telegram_task = asyncio.create_task(telegram.poll_forever(), name="telegram-controller")
    try:
        yield
    finally:
        # Do not cancel an entry between FILLED and exchange-side protection.
        await engine.request_stop()
        if telegram_task is not None:
            telegram_task.cancel()
            await asyncio.gather(telegram_task, return_exceptions=True)
        try:
            await engine_task
        finally:
            await client.close()


app = create_api(settings, store)
app.router.lifespan_context = lifespan
