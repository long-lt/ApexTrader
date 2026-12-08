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
settings = get_settings()
store = Store(settings.database_path)
client = BinanceFuturesClient(settings)
engine = TradingEngine(settings, client, store)
telegram = TelegramController(settings, store)


@asynccontextmanager
async def lifespan(_: FastAPI):
    tasks: list[asyncio.Task] = []
    if settings.trading_enabled:
        logging.getLogger(__name__).warning("Demo order execution has been explicitly enabled")
    tasks.append(asyncio.create_task(engine.run_forever(), name="trading-engine"))
    if settings.telegram_bot_token.get_secret_value() and settings.telegram_user_ids:
        tasks.append(asyncio.create_task(telegram.poll_forever(), name="telegram-controller"))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()


app = create_api(settings, store)
app.router.lifespan_context = lifespan
