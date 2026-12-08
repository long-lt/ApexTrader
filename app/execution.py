from __future__ import annotations

import logging
import uuid
from decimal import Decimal

from app.binance import BinanceFuturesClient
from app.models import RiskDecision, TradingSignal
from app.storage import Store

logger = logging.getLogger(__name__)


class ExecutionService:
    def __init__(self, client: BinanceFuturesClient, store: Store) -> None:
        self.client = client
        self.store = store

    async def execute(self, signal: TradingSignal, decision: RiskDecision) -> dict:
        if not decision.approved:
            raise ValueError(f"Risk decision rejected: {decision.reason}")
        if not self.client.settings.orders_allowed:
            raise RuntimeError("Demo order execution is disabled by configuration")
        await self.client.prepare_symbol(signal.symbol, self.client.settings.leverage)
        client_order_id = f"apx_{signal.signal_id[:20]}"
        self.store.add_event("ORDER_SUBMITTING", {"signal_id": signal.signal_id, "side": signal.side.value, "qty": decision.quantity}, signal.symbol)
        # A timeout from this call is UNKNOWN. The adapter deliberately does not retry it.
        entry = await self.client.place_market_order(
            signal.symbol, signal.side.entry_order_side, decision.quantity, client_order_id
        )
        executed_qty = Decimal(str(entry.get("executedQty", decision.quantity)))
        avg_price = Decimal(str(entry.get("avgPrice") or signal.reference_price))
        if executed_qty <= 0:
            raise RuntimeError("Entry order returned no executed quantity; reconcile on Binance")
        exit_side = signal.side.exit_order_side
        stop_id = f"apxs_{uuid.uuid4().hex[:20]}"
        take_id = f"apxt_{uuid.uuid4().hex[:20]}"
        stop_created = False
        stop = None
        try:
            stop = await self.client.place_close_position_algo(
                signal.symbol, exit_side, "STOP_MARKET", signal.stop_price, stop_id
            )
            stop_created = str(stop.get("algoStatus", "NEW")).upper() == "NEW"
            if not stop_created:
                raise RuntimeError(f"Stop Algo order was not accepted: {stop}")
            take = await self.client.place_close_position_algo(
                signal.symbol, exit_side, "TAKE_PROFIT_MARKET", signal.take_profit_price, take_id
            )
            if str(take.get("algoStatus", "NEW")).upper() != "NEW":
                raise RuntimeError(f"Take-profit Algo order was not accepted: {take}")
        except Exception:
            logger.exception("Protective order setup failed for %s; attempting emergency reduce-only close", signal.symbol)
            if stop_created and stop and stop.get("algoId") is not None:
                try:
                    await self.client.cancel_algo_order(signal.symbol, stop["algoId"])
                except Exception:
                    logger.critical("Failed to cancel orphan Stop Algo order for %s", signal.symbol, exc_info=True)
            # A position without confirmed protection must not be left unattended.
            try:
                await self.client.place_market_order(
                    signal.symbol, exit_side, executed_qty, f"apxc_{uuid.uuid4().hex[:20]}", reduce_only=True
                )
            except Exception:
                logger.critical("Emergency close failed for %s: manual intervention required", signal.symbol, exc_info=True)
            self.store.add_event(
                "PROTECTION_FAILED",
                {"entry": entry, "stop_created": stop_created, "manual_review_required": True},
                signal.symbol,
            )
            raise
        result = {
            "symbol": signal.symbol,
            "signal_id": signal.signal_id,
            "entry_order": entry,
            "stop_order": stop,
            "take_profit_order": take,
            "executed_qty": str(executed_qty),
            "average_price": str(avg_price),
            "risk_amount": str(decision.risk_amount),
        }
        self.store.add_event("POSITION_PROTECTED", result, signal.symbol)
        return result
