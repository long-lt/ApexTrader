from __future__ import annotations

import asyncio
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
    """An order may have reached Binance; query it by client ID before any retry."""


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

    @staticmethod
    def _is_order_mutation(method: str, path: str) -> bool:
        return method.upper() in {"POST", "PUT", "DELETE"} and path in {
            "/fapi/v1/order", "/fapi/v1/algoOrder"
        }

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
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.DecodingError) as exc:
            if signed and self._is_order_mutation(method, path):
                raise OrderOutcomeUnknown(
                    "Order mutation timed out; reconcile by the supplied client ID before retry"
                ) from exc
            raise BinanceAPIError(f"Network error calling Binance: {exc}") from exc
        if response.is_error:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text[:500]
            if signed and self._is_order_mutation(method, path):
                code = detail.get("code") if isinstance(detail, dict) else None
                message = str(detail.get("msg", "")) if isinstance(detail, dict) else str(detail)
                known_503_failure = (
                    response.status_code == 503
                    and isinstance(detail, dict)
                    and message.strip() in {
                        "Service Unavailable.",
                        "Request throttled by system-level protection",
                    }
                )
                unknown_5xx = response.status_code >= 500 and not known_503_failure
                if response.status_code == 408 or code in {-1000, -1001, -1006, -1007} or unknown_5xx:
                    raise OrderOutcomeUnknown(
                        f"Binance returned ambiguous order outcome ({response.status_code}, {code}): {message}"
                    )
            raise BinanceAPIError(f"Binance HTTP {response.status_code}: {detail}")
        try:
            data = response.json()
            if signed and self._is_order_mutation(method, path):
                algo = path.endswith("/algoOrder")
                status = "algoStatus" if algo else "status"
                identity = "algoId" if algo else "orderId"
                cancel_ack = algo and method == "DELETE" and isinstance(data, dict) and str(data.get("code")) == "200"
                expected_id = query_params.get("newClientOrderId") or query_params.get("clientAlgoId") or query_params.get("origClientOrderId")
                if expected_id and (not isinstance(data, dict) or data.get("clientAlgoId" if algo else "clientOrderId") != expected_id):
                    raise OrderOutcomeUnknown("Mutation acknowledgement has no matching client identity")
                order_states = (
                    {"NEW", "TRIGGERING", "TRIGGERED", "FINISHED", "CANCELED", "EXPIRED", "REJECTED"}
                    if algo else {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED",
                                  "EXPIRED_IN_MATCH", "REJECTED"}
                )
                if not cancel_ack and (
                    not isinstance(data, dict) or not str(data.get(identity, "")).isdigit()
                    or not isinstance(data.get(status), str) or data[status] not in order_states
                ):
                    raise OrderOutcomeUnknown("Missing order acknowledgement; reconcile by client ID")
            return data
        except ValueError as exc:
            if signed and self._is_order_mutation(method, path):
                raise OrderOutcomeUnknown(
                    "Invalid JSON after order mutation; reconcile by client ID before any retry"
                ) from exc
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

    async def positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request(
            "GET", "/fapi/v3/positionRisk", {"symbol": symbol}, signed=True
        )

    async def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/openOrders", {"symbol": symbol}, signed=True)

    async def open_algo_orders(self, symbol: str) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol}, signed=True)

    async def get_algo_order(
        self, *, algo_id: str | int | None = None, client_algo_id: str | None = None
    ) -> dict[str, Any]:
        if algo_id is None and not client_algo_id:
            raise ValueError("algo_id or client_algo_id is required")
        return await self.request(
            "GET", "/fapi/v1/algoOrder",
            {"algoId": algo_id, "clientAlgoId": client_algo_id}, signed=True,
        )

    async def leverage_brackets(self, symbol: str) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol}, signed=True)

    async def user_trades_for_order(self, symbol: str, order_id: int) -> list[dict[str, Any]]:
        """Read actual fills for one just-created order, rather than relying on RESULT response fields."""
        return await self.request(
            "GET", "/fapi/v1/userTrades",
            {"symbol": symbol, "orderId": order_id, "limit": 1000}, signed=True,
        )

    async def trades_since(self, symbol: str, from_id: int) -> list[dict[str, Any]]:
        return await self.request("GET", "/fapi/v1/userTrades",
                                  {"symbol": symbol, "fromId": from_id, "limit": 1000}, signed=True)

    async def income_history(
        self, start_time_ms: int, end_time_ms: int | None = None, *, max_pages: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all income pages; refuse a silently truncated ledger."""
        cursor = start_time_ms
        collected: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for _ in range(max_pages):
            rows = await self.request(
                "GET", "/fapi/v1/income",
                {"startTime": cursor, "endTime": end_time_ms, "limit": 1000}, signed=True,
            )
            if not isinstance(rows, list):
                raise BinanceAPIError("Binance income history response was not a list")
            new_count = 0
            for row in rows:
                identity = (
                    row.get("tranId"), row.get("time"), row.get("symbol"),
                    row.get("incomeType"), row.get("income"),
                )
                if identity not in seen:
                    seen.add(identity)
                    collected.append(row)
                    new_count += 1
            if len(rows) < 1000:
                return collected
            latest_time = max(int(row["time"]) for row in rows if row.get("time") is not None)
            if latest_time < cursor or new_count == 0:
                raise BinanceAPIError(
                    "Income pagination cannot advance without risking omitted same-timestamp records"
                )
            # Overlap the boundary timestamp; deduplication above removes already-seen rows.
            cursor = latest_time
            if end_time_ms is not None and cursor > end_time_ms:
                return collected
        raise BinanceAPIError("Income history exceeded pagination safety limit; refusing partial ledger")

    async def open_interest(self, symbol: str) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v1/openInterest", {"symbol": symbol})

    async def open_interest_history(
        self, symbol: str, *, period: str = "15m", limit: int = 96
    ) -> list[dict[str, Any]]:
        if period not in {"5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}:
            raise ValueError("Unsupported open-interest history period")
        if not 1 <= limit <= 500:
            raise ValueError("Open-interest history limit must be between 1 and 500")
        return await self.request(
            "GET", "/futures/data/openInterestHist",
            {"symbol": symbol, "period": period, "limit": limit},
        )

    async def derivatives_market_data(self, symbol: str) -> dict[str, Any]:
        """Fetch current mark/funding/open-interest plus a short OI history for analytics."""
        # Mark/index/funding are required for signal evaluation. Open interest is
        # optional analytics and must never prevent the existing Hybrid strategy.
        premium = await self.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})
        try:
            interest = await self.open_interest(symbol)
        except BinanceAPIError:
            interest = None
        try:
            interest_history = await self.open_interest_history(symbol, period="15m", limit=96)
        except BinanceAPIError:
            interest_history = []
        return {
            "premium_index": premium,
            "open_interest": interest,
            "open_interest_history": interest_history,
        }

    async def funding_history(
        self,
        symbol: str,
        start_time_ms: int,
        end_time_ms: int | None = None,
        *,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch historical funding rates in ascending order without silently truncating."""
        cursor = start_time_ms
        collected: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for _ in range(max_pages):
            rows = await self.request(
                "GET", "/fapi/v1/fundingRate",
                {"symbol": symbol, "startTime": cursor, "endTime": end_time_ms, "limit": 1000},
            )
            if not isinstance(rows, list):
                raise BinanceAPIError("Binance funding history response was not a list")
            new_count = 0
            for row in rows:
                identity = (row.get("symbol"), row.get("fundingTime"), row.get("fundingRate"))
                if identity not in seen:
                    seen.add(identity)
                    collected.append(row)
                    new_count += 1
            if len(rows) < 1000:
                return sorted(collected, key=lambda row: int(row["fundingTime"]))
            latest_time = max(int(row["fundingTime"]) for row in rows if row.get("fundingTime") is not None)
            if latest_time < cursor or new_count == 0:
                raise BinanceAPIError(
                    "Funding pagination cannot advance without risking omitted boundary records"
                )
            cursor = latest_time
            if end_time_ms is not None and cursor > end_time_ms:
                return sorted(collected, key=lambda row: int(row["fundingTime"]))
        raise BinanceAPIError("Funding history exceeded pagination safety limit; refusing partial history")

    async def prepare_symbol(self, symbol: str, leverage: int) -> None:
        """Enforce one-way mode and isolated margin before opening a Demo position."""
        mode = await self.request("GET", "/fapi/v1/positionSide/dual", signed=True)
        if str(mode.get("dualSidePosition", "false")).lower() == "true":
            raise BinanceAPIError("Account is in Hedge Mode; ApexTrader requires One-way Mode")
        try:
            await self.request("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
        except BinanceAPIError as exc:
            if "-4046" not in str(exc) and "No need to change margin type" not in str(exc):
                raise
        await self.request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, signed=True)

    async def place_market_order(
        self, symbol: str, side: str, quantity: Decimal, client_id: str, *, reduce_only: bool = False
    ) -> dict[str, Any]:
        if not self.settings.orders_allowed:
            raise BinanceAPIError("Order submission is locked; enable Demo trading and acknowledge Demo orders")
        params: dict[str, Any] = {
            "symbol": symbol, "side": side, "type": "MARKET",
            "quantity": format(quantity, "f"), "newClientOrderId": client_id,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        return await self.request("POST", "/fapi/v1/order", params, signed=True)

    async def cancel_order(self, symbol: str, client_order_id: str) -> dict[str, Any]:
        return await self.request(
            "DELETE", "/fapi/v1/order",
            {"symbol": symbol, "origClientOrderId": client_order_id}, signed=True,
        )

    async def place_close_position_algo(
        self, symbol: str, side: str, order_type: str, trigger_price: Decimal, client_id: str
    ) -> dict[str, Any]:
        if not self.settings.orders_allowed:
            raise BinanceAPIError("Algo order submission is locked")
        if order_type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            raise ValueError("Unsupported protective order type")
        params = {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": order_type,
            "triggerPrice": format(trigger_price, "f"), "workingType": "MARK_PRICE",
            "closePosition": "true", "priceProtect": "TRUE", "clientAlgoId": client_id,
        }
        return await self.request("POST", "/fapi/v1/algoOrder", params, signed=True)

    async def cancel_algo_order(self, symbol: str, algo_id: str | int) -> dict[str, Any]:
        return await self.request("DELETE", "/fapi/v1/algoOrder", {"symbol": symbol, "algoId": algo_id}, signed=True)

    async def get_order_by_client_id(self, symbol: str, client_id: str) -> dict[str, Any]:
        return await self.request("GET", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id}, signed=True)
