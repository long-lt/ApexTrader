from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.config import Settings
from app.storage import Store

logger = logging.getLogger(__name__)


class TelegramController:
    def __init__(
        self, settings: Settings, store: Store, entry_lock: asyncio.Lock | None = None
    ) -> None:
        self.settings = settings
        self.store = store
        self.entry_lock = entry_lock or asyncio.Lock()
        self.offset = 0

    async def _call(self, client: httpx.AsyncClient, method: str, payload: dict[str, Any] | None = None) -> dict:
        token = self.settings.telegram_bot_token.get_secret_value()
        response = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload or {})
        response.raise_for_status()
        return response.json()

    async def poll_forever(self) -> None:
        token = self.settings.telegram_bot_token.get_secret_value()
        allowed = self.settings.telegram_user_ids
        if not token or not allowed:
            return
        async with httpx.AsyncClient(timeout=35) as client:
            while True:
                try:
                    response = await self._call(client, "getUpdates", {"offset": self.offset, "timeout": 25})
                    for update in response.get("result", []):
                        self.offset = max(self.offset, int(update["update_id"]) + 1)
                        message = update.get("message", {})
                        user_id = message.get("from", {}).get("id")
                        if user_id not in allowed:
                            continue
                        text = str(message.get("text", "")).strip().split("@", 1)[0]
                        await self._handle(client, message.get("chat", {}).get("id"), text)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Exception messages may embed the request URL, which contains the bot token.
                    logger.warning("Telegram polling failed (%s)", type(exc).__name__)
                    await asyncio.sleep(3)

    async def _handle(self, client: httpx.AsyncClient, chat_id: int | None, command: str) -> None:
        state = self.store.get_state("trading_state", "RUNNING")
        if command == "/status":
            reply = f"ApexTrader DEMO\nState: {state}\nOrder execution enabled: {self.settings.orders_allowed}"
        elif command == "/pause":
            async with self.entry_lock:
                state = self.store.get_state("trading_state", "RUNNING")
                if state == "RUNNING":
                    self.store.set_state("trading_state", "PAUSED")
                    reply = "Đã pause: không mở vị thế mới; các lệnh bảo vệ hiện hữu không bị hủy."
                else:
                    reply = f"Không thay đổi trạng thái {state}; khóa rủi ro/khẩn cấp được giữ nguyên."
        elif command == "/kill":
            async with self.entry_lock:
                self.store.set_state("trading_state", "HALTED")
            reply = "KILL SWITCH: đã khóa mở lệnh mới. Kiểm tra vị thế và lệnh bảo vệ trên Binance Demo."
        elif command == "/resume":
            async with self.entry_lock:
                state = self.store.get_state("trading_state", "RUNNING")
                if state in {"RISK_LOCKED", "HALTED"}:
                    reply = "Không thể resume trạng thái khóa rủi ro/khẩn cấp qua Telegram. Cần xử lý và xác nhận qua vận hành."
                elif state == "PAUSED":
                    self.store.set_state("trading_state", "RUNNING")
                    reply = "Đã resume scan. Cấu hình Demo order gate vẫn được áp dụng."
                else:
                    reply = f"Không cần resume; trạng thái hiện tại là {state}."
        else:
            reply = "Lệnh hỗ trợ: /status /pause /resume /kill"
        await self._call(client, "sendMessage", {"chat_id": chat_id, "text": reply})
