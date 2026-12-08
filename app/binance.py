from __future__ import annotations

import hashlib
import hmac
import time
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import DEMO_REST_URL, Settings


class BinanceAPIError(RuntimeError):
    pass


class OrderOutcomeUnknown(BinanceAPIError):
    """A timed-out order request must be reconciled; never blindly resubmitted."""


class BinanceFuturesClient:
    """Small USDⓈ-M Futures REST adapter pinned to Binance Demo."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        if settings.binance_rest_url.rstrip("/") != DEMO_REST_URL:
            raise ValueError("Refusing to initialize a non-Demo Binance endpoint")
        self.settings = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
        self._owns_http = http is None

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _signed_query(self, params: dict[str, Any]) -> str:
        secret = self.settings.binance_api_secret.get_secret_value()
        if not secret:
            raise BinanceAPIError("BINANCE_API_SECRET is not configured")
        values = {k: v for k, v in params.items() if v is not None}
        values["timestamp"] = int(time.time() * 1000)
        values.setdefault("recvWindow", 5000)
        query = urlencode(values)
        signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        return f"{query}&signature={signature}"

    async def request(
        self, method: str, path: str, params: dict[str, Any] | None = None, *, signed: bool = False
    ) -> Any:
        query_params = params or {}
        headers: dict[str, str] = {}
        if signed:
            if not self.settings.binance_api_key.get_secret_value():
                raise BinanceAPIError("BINANCE_API_KEY is not configured")
            headers["X-MBX-APIKEY"] = self.settings.binance_api_key.get_secret_value()
            query = self._signed_query(query_params)
        else:
            query = urlencode({k: v for k, v in query_params.items() if v is not None})
        url = f"{DEMO_REST_URL}{path}" + (f"?{query}" if query else "")
        try:
            response = await self._http.request(method, url, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if signed and method.upper() in {"POST", "PUT", "DELETE"} and path.endswith(("/order", "/algoOrder")):
                raise OrderOutcomeUnknown("Order request timed out; reconcile by client ID before retry") from exc
            raise BinanceAPIError(f"Network error calling Binance: {exc}") from exc
        if response.is_error:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text[:500]
            raise BinanceAPIError(f"Binance HTTP {response.status_code}: {detail}")
        try:
            return response.json()
        except ValueError as exc:
            raise BinanceAPIError("Binance returned invalid JSON") from exc

    async def exchange_info(self) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v1/exchangeInfo")

    async def klines(self, symbol: str, interval: str, limit: int = 300) -> list[list[Any]]:
        return await self.request("GET", "/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})

    async def mark_price(self, symbol: str) -> Decimal:
        data = await self.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})
        return Decimal(str(data["markPrice"]))

    async def book_ticker(self, symbol: str) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v1/ticker/bookTicker", {"symbol": symbol})

    async def account(self) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v3/account", signed=True)

    async def positions(self) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v3/positionRisk", signed=True)

    async def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/openOrders", {"symbol": symbol}, signed=True)

    async def income_history(self, start_time_ms: int) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/income", {"startTime": start_time_ms, "limit": 1000}, signed=True)

    async def prepare_symbol(self, symbol: str, leverage: int) -> None:
        """Enforce one-way mode and isolated margin before opening a Demo position."""
        mode = await self.request("GET", "/fapi/v1/positionSide/dual", signed=True)
        if str(mode.get("dualSidePosition", "false")).lower() == "true":
            raise BinanceAPIError("Account is in Hedge Mode; ApexTrader v0.1 requires One-way Mode")
        try:
            await self.request("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
        except BinanceAPIError as exc:
            # Binance returns -4046 when the symbol is already using the requested margin type.
            if "-4046" not in str(exc) and "No need to change margin type" not in str(exc):
                raise
        await self.request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, signed=True)

    async def place_market_order(self, symbol: str, side: str, quantity: Decimal, client_id: str, *, reduce_only: bool = False) -> dict[str, Any]:
        if not self.settings.orders_allowed:
            raise BinanceAPIError("Order submission is locked; enable Demo trading and acknowledge Demo orders")
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": format(quantity, "f"),
            "newClientOrderId": client_id,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        return await self.request("POST", "/fapi/v1/order", params, signed=True)

    async def place_close_position_algo(self, symbol: str, side: str, order_type: str, trigger_price: Decimal, client_id: str) -> dict[str, Any]:
        if not self.settings.orders_allowed:
            raise BinanceAPIError("Algo order submission is locked")
        if order_type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            raise ValueError("Unsupported protective order type")
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "triggerPrice": format(trigger_price, "f"),
            "workingType": "MARK_PRICE",
            "closePosition": "true",
            "priceProtect": "TRUE",
            "clientAlgoId": client_id,
        }
        return await self.request("POST", "/fapi/v1/algoOrder", params, signed=True)

    async def cancel_algo_order(self, symbol: str, algo_id: str | int) -> dict[str, Any]:
        return await self.request("DELETE", "/fapi/v1/algoOrder", {"symbol": symbol, "algoId": algo_id}, signed=True)

    async def get_order_by_client_id(self, symbol: str, client_id: str) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id}, signed=True)
