from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from urllib.parse import urlencode

import websockets

from app.config import Settings

logger = logging.getLogger(__name__)


class DemoMarketStream:
    """Reconnectable public market stream, pinned to Binance Futures Demo."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.url = settings.binance_ws_url.rstrip("/")

    async def messages(self) -> AsyncIterator[dict]:
        streams = []
        for symbol in self.settings.symbol_list:
            lower = symbol.lower()
            streams.extend([f"{lower}@kline_15m", f"{lower}@kline_1h", f"{lower}@markPrice@1s"])
        url = f"{self.url}/stream?{urlencode({'streams': '/'.join(streams)})}"
        delay = 1
        while True:
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, close_timeout=5) as ws:
                    delay = 1
                    async for raw in ws:
                        payload = json.loads(raw)
                        if isinstance(payload, dict) and "data" in payload:
                            yield payload["data"]
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Demo market stream disconnected; reconnecting in %ss", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
