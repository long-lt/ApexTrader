from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from decimal import Decimal
from typing import Any

from app.binance import BinanceAPIError, BinanceFuturesClient, OrderOutcomeUnknown
from app.models import RiskDecision, Side, TradingSignal
from app.order_lifecycle import OrderLifecycle, OrderState
from app.reconciliation import reconcile_positions
from app.risk import parse_symbol_filters, round_to_tick
from app.storage import Store

logger = logging.getLogger(__name__)


class ExecutionService:
    def __init__(self, client: BinanceFuturesClient, store: Store, *, stop_event: asyncio.Event | None = None) -> None:
        self.client = client
        self.store = store
        self.storage_failed = False
        self.stop_event = stop_event

    def _save_entry_order(
        self, signal: TradingSignal, client_id: str, decision: RiskDecision,
        lifecycle: OrderLifecycle, entry: dict[str, Any] | None = None,
    ) -> None:
        existing = self.store.get_order(client_id)
        payload = dict(existing["payload"]) if existing else {}
        payload.update(entry or {})
        payload["_signal"] = {
            "side": signal.side.value,
            "reference_price": str(signal.reference_price),
            "stop_price": str(signal.stop_price),
            "take_profit_price": str(signal.take_profit_price),
        }
        payload.setdefault("_recovery", {}).setdefault("stage", "PREPARING")
        row = entry or {}
        self.store.upsert_order(
            client_order_id=client_id, symbol=signal.symbol, signal_id=signal.signal_id,
            order_type="MARKET", side=signal.side.entry_order_side,
            quantity=decision.quantity,
            executed_qty=Decimal(str(row.get("executedQty", "0"))),
            average_price=Decimal(str(row.get("avgPrice", "0") or "0")),
            status=lifecycle.state.value, payload=payload,
        )

    async def _place_algo_or_resolve(
        self, symbol: str, side: str, order_type: str, trigger_price: Decimal, client_id: str
    ) -> dict[str, Any]:
        try:
            result = await self.client.place_close_position_algo(
                symbol, side, order_type, trigger_price, client_id
            )
            status = str(result.get("algoStatus", "")).upper()
            if not status:
                result = await self.client.get_algo_order(client_algo_id=client_id)
                status = str(result.get("algoStatus", "")).upper()
            if status != "NEW" and not (order_type == "TAKE_PROFIT_MARKET" and status in {"TRIGGERED", "FINISHED"}):
                raise RuntimeError(f"{order_type} Algo order was not confirmed active: {result}")
            return result
        except OrderOutcomeUnknown as exc:
            # Never send a second POST. Query the Algo client ID to discover the first result.
            try:
                result = await self.client.get_algo_order(client_algo_id=client_id)
            except Exception as lookup_error:
                raise OrderOutcomeUnknown(
                    f"{order_type} outcome unknown and Algo lookup failed; trading must halt"
                ) from lookup_error
            status = str(result.get("algoStatus", "")).upper()
            if status != "NEW" and not (order_type == "TAKE_PROFIT_MARKET" and status in {"TRIGGERED", "FINISHED"}):
                raise OrderOutcomeUnknown(
                    f"{order_type} lookup returned non-open state {status or 'missing'}"
                ) from exc
            return result

    async def _cancel_known_protection(self, symbol: str, client_ids: set[str]) -> None:
        if not client_ids:
            return
        orders = await self.client.open_algo_orders(symbol)
        by_client_id = {str(row.get("clientAlgoId", "")): row for row in orders}
        terminal = {"CANCELED", "EXPIRED", "FINISHED", "TRIGGERED", "REJECTED"}
        for client_id in client_ids:
            order = by_client_id.get(client_id)
            if order is None:
                try:
                    order = await self.client.get_algo_order(client_algo_id=client_id)
                except BinanceAPIError as exc:
                    if "-2013" in str(exc):
                        continue
                    raise
            status = str(order.get("algoStatus", "")).upper()
            if status in terminal:
                continue
            if status != "NEW":
                raise RuntimeError(
                    f"Cannot verify Algo status for {client_id}: {status or 'missing'}"
                )
            algo_id = order.get("algoId")
            if algo_id is None:
                raise RuntimeError(f"Cannot cancel protection {client_id}: missing algoId")
            try:
                await self.client.cancel_algo_order(symbol, algo_id)
            except Exception:
                # The authoritative follow-up query decides whether the order is terminal.
                pass
            current = await self.client.get_algo_order(algo_id=algo_id)
            final_status = str(current.get("algoStatus", "")).upper()
            if final_status not in terminal:
                raise RuntimeError(
                    f"Protection cancellation is not confirmed for {client_id}: {final_status or 'missing'}"
                )

    async def _emergency_close_and_verify(
        self, symbol: str, exit_side: str, quantity: Decimal, client_id: str,
        protection_ids: set[str],
    ) -> bool:
        # Resolve a previous attempt before sending any POST. Only an explicit
        # not-found response permits the first submission; all other lookup
        # failures are uncertain and must fail closed.
        try:
            await self.client.get_order_by_client_id(symbol, client_id)
        except BinanceAPIError as lookup_error:
            if "-2013" not in str(lookup_error):
                raise OrderOutcomeUnknown(
                    "Emergency-close client ID lookup failed; refusing a duplicate POST"
                ) from lookup_error
            try:
                await self.client.place_market_order(
                    symbol, exit_side, quantity, client_id, reduce_only=True
                )
            except OrderOutcomeUnknown:
                # Do not repeat. Verify by the same stable client ID.
                await self.client.get_order_by_client_id(symbol, client_id)
        amount = await self._verified_position_amount(symbol, protection_client_ids=protection_ids)
        return amount == Decimal("0")

    async def _verified_position_amount(
        self, symbol: str, *, protection_client_ids: set[str] | None = None
    ) -> Decimal:
        """Accept an empty Position Information V3 result as flat only after order checks."""
        async def read_amount() -> Decimal:
            rows = await self.client.positions(symbol)
            if not isinstance(rows, list) or any(row.get("symbol") != symbol for row in rows):
                raise RuntimeError(f"Invalid position snapshot for {symbol}")
            if len(rows) > 1:
                raise RuntimeError(f"Ambiguous position for {symbol}")
            value = Decimal(str(rows[0]["positionAmt"])) if rows else Decimal("0")
            if not value.is_finite():
                raise ValueError("Invalid position amount")
            return value

        amount = await read_amount()
        if amount == 0:
            known = protection_client_ids or set()
            orders, algos = await asyncio.gather(self.client.open_orders(symbol), self.client.open_algo_orders(symbol))
            if orders or any(row.get("clientAlgoId") not in known for row in algos):
                raise RuntimeError(f"Unexpected open orders for flat {symbol}")
            if await read_amount() != 0:
                raise RuntimeError(f"Position changed during flat verification for {symbol}")
            if known:
                await self._cancel_known_protection(symbol, known)
                if await self.client.open_algo_orders(symbol) or await self.client.open_orders(symbol) or await read_amount() != 0:
                    raise RuntimeError(f"Cleanup not verified for {symbol}")
        return amount

    async def _ledger(self, symbol, client_id, order_id, quantity):
        fills = await self.client.user_trades_for_order(symbol, int(order_id))
        for fill in fills:
            qty, price, fee = (Decimal(str(fill[key])) for key in ("qty", "price", "commission"))
            if (not all(x.is_finite() for x in (qty, price, fee)) or min(qty, price) <= 0
                or fill.get("symbol", symbol) != symbol or str(fill.get("orderId", order_id)) != str(order_id)):
                raise ValueError("Invalid fill data")
            self.store.add_fill(trade_id=str(fill["id"]), client_order_id=client_id, symbol=symbol,
                                quantity=qty, price=price, commission=fee, payload=fill)
        if self.store.fill_quantity_for_order(client_id) != quantity:
            raise RuntimeError("Incomplete fill ledger")
        return fills

    async def _verify_open_entry(self, symbol, client_id, order_id, side, amount):
        fills = await self._ledger(symbol, client_id, order_id, abs(amount))
        history = await self.client.trades_since(symbol, min(int(f["id"]) for f in fills))
        if (not history or len(history) >= 1000
            or {int(f["id"]) for f in history} != {int(f["id"]) for f in fills}
            or sum((Decimal(str(f["qty"])) for f in history), Decimal(0)) != abs(amount)
            or any(str(f["orderId"]) != str(order_id) or f["side"] != side
                   or Decimal(str(f["realizedPnl"])) != 0 for f in history)
            or await self._verified_position_amount(symbol) != amount):
            raise RuntimeError("Trade history cannot establish position identity")

    async def execute(self, signal: TradingSignal, decision: RiskDecision) -> dict[str, Any]:
        if (
            self.storage_failed
            or self.store.get_state("trading_state", "RUNNING") in {"HALTED", "PAUSED", "RISK_LOCKED"}
            or self.store.pending_entry_orders()
        ):
            raise RuntimeError("Entry is blocked pending reconciliation")
        try:
            return await self._execute(signal, decision)
        except sqlite3.Error:
            self.storage_failed = True
            raise

    async def _execute(self, signal: TradingSignal, decision: RiskDecision) -> dict[str, Any]:
        if not decision.approved:
            raise ValueError(f"Risk decision rejected: {decision.reason}")
        if not self.client.settings.orders_allowed:
            raise RuntimeError("Demo order execution is disabled by configuration")

        # Obtain exchange filters before creating exposure and reuse the snapshot
        # for protective prices after the fill.
        filters = parse_symbol_filters(await self.client.exchange_info(), signal.symbol)
        await self.client.prepare_symbol(signal.symbol, self.client.settings.leverage)
        # This is an explicit, successful configuration action; never infer margin mode
        # from optional fields in a positionRisk response.
        self.store.set_state(f"margin_mode:{signal.symbol}", "ISOLATED")
        client_order_id = f"apx_{signal.signal_id[:20]}"
        lifecycle = OrderLifecycle()
        lifecycle.transition(OrderState.SUBMITTING)
        self._save_entry_order(signal, client_order_id, decision, lifecycle)
        self.store.add_event(
            "ORDER_SUBMITTING",
            {"signal_id": signal.signal_id, "side": signal.side.value, "qty": decision.quantity,
             "client_order_id": client_order_id},
            signal.symbol,
        )

        book = await self.client.book_ticker(signal.symbol)
        bid, ask = (Decimal(str(book[k])) for k in ("bidPrice", "askPrice"))
        if (not bid.is_finite() or not ask.is_finite() or not 0 < bid < ask
            or not -5000 <= int(time.time()*1000) - int(book["time"]) <= 90000
            or (ask-bid)*20000/(ask+bid) > Decimal(str(self.client.settings.max_spread_bps))):
            lifecycle.transition(OrderState.REJECTED)
            self._save_entry_order(signal, client_order_id, decision, lifecycle)
            self.store.set_order_recovery_stage(client_order_id, "RESOLVED")
            return {"status": "REJECTED", "reason": "Invalid, stale or wide book"}

        if self.stop_event is not None and self.stop_event.is_set():
            self.store.release_prepared_entry(client_order_id)
            return {"status": "REJECTED", "reason": "Shutdown requested"}
        self.store.set_order_recovery_stage(client_order_id, "SUBMITTING")
        mark_time = signal.mark_source_time_ms
        now_ms = int(time.time() * 1000)
        mark_age_ms = None if mark_time is None else now_ms - int(mark_time)
        if mark_age_ms is None or mark_age_ms < -5_000 or mark_age_ms > 90_000:
            reason = f"Mark price timestamp is missing or stale (age_ms={mark_age_ms})"
            lifecycle.transition(OrderState.REJECTED)
            self._save_entry_order(
                signal, client_order_id, decision, lifecycle, {"error": reason}
            )
            self.store.set_order_recovery_stage(client_order_id, "RESOLVED")
            self.store.add_event(
                "ENTRY_SUPPRESSED_STALE_MARK",
                {"client_order_id": client_order_id, "mark_source_time_ms": mark_time,
                 "mark_age_ms": mark_age_ms, "max_age_ms": 90_000},
                signal.symbol,
            )
            return {"status": "REJECTED", "reason": reason}

        try:
            entry = await self.client.place_market_order(
                signal.symbol, signal.side.entry_order_side, decision.quantity, client_order_id
            )
        except OrderOutcomeUnknown as exc:
            lifecycle.transition(OrderState.UNKNOWN)
            try:
                self._save_entry_order(signal, client_order_id, decision, lifecycle, {"error": str(exc)})
                self.store.add_event(
                    "ORDER_OUTCOME_UNKNOWN",
                    {"client_order_id": client_order_id, "action": "query_by_client_order_id_only"},
                    signal.symbol,
                )
            except sqlite3.Error:
                self.storage_failed = True
            try:
                entry = await self.client.get_order_by_client_id(signal.symbol, client_order_id)
            except Exception as lookup_error:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "ORDER_RECONCILIATION_REQUIRED",
                    {"client_order_id": client_order_id, "lookup_error": str(lookup_error),
                     "manual_review_required": True},
                    signal.symbol,
                )
                raise OrderOutcomeUnknown(
                    "Order outcome remains unknown; trading halted. Do not resubmit automatically."
                ) from lookup_error
        except BinanceAPIError as exc:
            lifecycle.transition(OrderState.REJECTED)
            self._save_entry_order(signal, client_order_id, decision, lifecycle, {"error": str(exc)})
            self.store.set_order_recovery_stage(client_order_id, "RESOLVED")
            self.store.add_event("ORDER_REJECTED", {"error": str(exc)}, signal.symbol)
            raise

        status_map = {
            "NEW": OrderState.NEW,
            "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED,
            "FILLED": OrderState.FILLED,
            "CANCELED": OrderState.CANCELED,
            "EXPIRED": OrderState.CANCELED,
            "EXPIRED_IN_MATCH": OrderState.CANCELED,
            "REJECTED": OrderState.REJECTED,
        }
        status = str(entry.get("status", "")).upper()
        target_state = status_map.get(status)
        if target_state is None:
            self.store.set_state("trading_state", "HALTED")
            raise RuntimeError(f"Unrecognized entry order status: {status or 'missing'}")
        if target_state != lifecycle.state:
            lifecycle.transition(target_state)

        try:
            executed_qty = Decimal(str(entry["executedQty"]))
            original_qty = Decimal(str(entry.get("origQty", decision.quantity)))
            if (not 0 <= executed_qty <= original_qty or original_qty != decision.quantity
                or (status == "FILLED" and executed_qty != original_qty)):
                raise ValueError("Invalid entry quantity")
        except (ArithmeticError, ValueError, KeyError):
            self.store.set_state("trading_state", "HALTED")
            raise
        if status in {"NEW", "PARTIALLY_FILLED"}:
            cancel_error: Exception | None = None
            try:
                self._save_entry_order(signal, client_order_id, decision, lifecycle, dict(entry, avgPrice="0"))
                self.store.set_order_recovery_stage(client_order_id, "CANCEL_REQUESTED")
            except sqlite3.Error:
                self.storage_failed = True
            try:
                await self.client.cancel_order(signal.symbol, client_order_id)
            except Exception as exc:
                cancel_error = exc
            try:
                entry = await self.client.get_order_by_client_id(signal.symbol, client_order_id)
            except Exception as lookup_error:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PARTIAL_FILL_RECONCILIATION_FAILED",
                    {"client_order_id": client_order_id,
                     "cancel_error": str(cancel_error) if cancel_error else None,
                     "lookup_error": str(lookup_error), "manual_review_required": True},
                    signal.symbol,
                )
                raise RuntimeError("Could not reconcile partial entry; trading halted") from lookup_error
            status = str(entry.get("status", "")).upper()
            target_state = status_map.get(status)
            if target_state is None:
                self.store.set_state("trading_state", "HALTED")
                raise RuntimeError(f"Unknown order status after cancel: {status}")
            if status not in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "FILLED"}:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PARTIAL_FILL_CANCEL_UNCONFIRMED",
                    {"client_order_id": client_order_id, "cancel_error": str(cancel_error) if cancel_error else None,
                     "exchange_status": status, "manual_review_required": True},
                    signal.symbol,
                )
                raise RuntimeError("Entry remainder is not confirmed canceled or filled; trading halted")
            if target_state != lifecycle.state:
                lifecycle.transition(target_state)
            try:
                final_qty = Decimal(str(entry["executedQty"]))
                if not executed_qty <= final_qty <= original_qty or (status == "FILLED" and final_qty != original_qty):
                    raise ValueError("Inconsistent final quantity")
                executed_qty = final_qty
            except (ArithmeticError, ValueError, KeyError):
                self.store.set_state("trading_state", "HALTED")
                raise

        if executed_qty <= 0:
            self._save_entry_order(signal, client_order_id, decision, lifecycle, entry)
            if lifecycle.state not in {OrderState.CANCELED, OrderState.REJECTED}:
                self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "ENTRY_NOT_FILLED",
                {"client_order_id": client_order_id, "status": lifecycle.state.value},
                signal.symbol,
            )
            self.store.set_order_recovery_stage(client_order_id, "RESOLVED")
            return {"status": lifecycle.state.value, "executed_qty": "0"}
        stop_distance = abs(signal.reference_price - signal.stop_price)
        target_distance = abs(signal.take_profit_price - signal.reference_price)
        exit_side = signal.side.exit_order_side
        stop_client_id = f"apxs_{signal.signal_id[:20]}"
        take_client_id = f"apxt_{signal.signal_id[:20]}"
        stop: dict[str, Any] | None = None
        take: dict[str, Any] | None = None
        already_flat = False
        try:
            avg_price = Decimal(str(entry.get("avgPrice", "0") or "0"))
            if avg_price <= 0 and executed_qty > 0:
                cum_quote = Decimal(str(entry.get("cumQuote", "0") or "0"))
                if cum_quote > 0:
                    avg_price = cum_quote / executed_qty
            self._save_entry_order(signal, client_order_id, decision, lifecycle, dict(entry, avgPrice=str(avg_price)))
            self.store.set_order_recovery_stage(client_order_id, "PROTECTION_PENDING")
            if avg_price <= 0:
                raise RuntimeError("Executed order has no valid average fill price")
            if stop_distance <= 0 or target_distance <= 0:
                raise RuntimeError("Signal has invalid protection distances")
            if signal.side is Side.LONG:
                stop_price = round_to_tick(avg_price - stop_distance, filters.tick_size, round_up=False)
                take_price = round_to_tick(avg_price + target_distance, filters.tick_size, round_up=True)
            else:
                stop_price = round_to_tick(avg_price + stop_distance, filters.tick_size, round_up=True)
                take_price = round_to_tick(avg_price - target_distance, filters.tick_size, round_up=False)
            if stop_price <= 0 or take_price <= 0:
                raise RuntimeError("Rebased protective price is not positive")
            if (signal.side is Side.LONG and not (stop_price < avg_price < take_price)) or (
                signal.side is Side.SHORT and not (take_price < avg_price < stop_price)
            ):
                raise RuntimeError("Rounded protective prices are not on the correct side of the fill")
            actual_stop_risk = executed_qty * abs(avg_price - stop_price)
            if actual_stop_risk > decision.risk_amount:
                raise RuntimeError(
                    f"Rounded stop risk {actual_stop_risk} exceeds approved risk {decision.risk_amount}"
                )

            stop = await self._place_algo_or_resolve(
                signal.symbol, exit_side, "STOP_MARKET", stop_price, stop_client_id
            )
            take = await self._place_algo_or_resolve(
                signal.symbol, exit_side, "TAKE_PROFIT_MARKET", take_price, take_client_id
            )
            active = {row.get("clientAlgoId") for row in await self.client.open_algo_orders(signal.symbol)
                      if row.get("algoStatus") == "NEW"}
            if not {stop_client_id, take_client_id} <= active:
                if await self._verified_position_amount(signal.symbol, protection_client_ids={stop_client_id, take_client_id}) == 0:
                    already_flat = True
                    self.store.set_order_recovery_stage(client_order_id, "FILL_LEDGER_PENDING")
                    await self._ledger(signal.symbol, client_order_id, entry["orderId"], executed_qty)
                    self.store.set_order_recovery_stage(client_order_id, "RESOLVED")
                    return {"status": "CLOSED"}
                raise RuntimeError("Protective pair is no longer active")
        except Exception as protection_error:
            logger.exception(
                "Protection preparation/placement failed for %s; attempting cleanup and emergency close",
                signal.symbol,
            )
            if isinstance(protection_error, sqlite3.Error):
                self.storage_failed = True
            if already_flat:
                self.store.set_state("trading_state", "HALTED")
                raise
            closed = False
            try:
                confirmed = await self.client.get_order_by_client_id(signal.symbol, client_order_id)
                if (confirmed.get("status") != status or Decimal(str(confirmed["executedQty"])) != executed_qty
                    or confirmed.get("orderId") != entry.get("orderId")):
                    raise RuntimeError("Filled entry identity not verified")
                amount = await self._verified_position_amount(signal.symbol, protection_client_ids={stop_client_id, take_client_id})
                if amount and amount != (executed_qty if signal.side is Side.LONG else -executed_qty):
                    raise RuntimeError("Position changed before emergency close")
                closed = not amount or await self._emergency_close_and_verify(
                    signal.symbol, exit_side, executed_qty, f"apxr_{signal.signal_id[:20]}", {stop_client_id, take_client_id}
                )
            except Exception:
                logger.critical(
                    "Emergency close failed for %s: manual intervention required",
                    signal.symbol, exc_info=True,
                )
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "PROTECTION_FAILED",
                {"client_order_id": client_order_id, "executed_qty": executed_qty,
                 "stop_order": stop, "take_order": take, "error": str(protection_error),
                 "emergency_close_verified": closed,
                 "manual_review_required": not closed},
                signal.symbol,
            )
            raise

        self.store.upsert_order(
            client_order_id=stop_client_id, symbol=signal.symbol, signal_id=signal.signal_id,
            order_type="STOP_MARKET", side=exit_side, quantity=executed_qty,
            executed_qty=Decimal("0"), average_price=Decimal("0"), status="NEW", payload=stop,
        )
        self.store.upsert_order(
            client_order_id=take_client_id, symbol=signal.symbol, signal_id=signal.signal_id,
            order_type="TAKE_PROFIT_MARKET", side=exit_side, quantity=executed_qty,
            executed_qty=Decimal("0"), average_price=Decimal("0"), status="NEW", payload=take,
        )
        result = {
            "symbol": signal.symbol, "signal_id": signal.signal_id,
            "entry_order": entry, "stop_order": stop, "take_profit_order": take,
            "executed_qty": str(executed_qty), "average_price": str(avg_price),
            "stop_price": str(stop_price), "take_profit_price": str(take_price),
            "risk_amount": str(decision.risk_amount),
        }
        self.store.save_position(
            symbol=signal.symbol, side=signal.side.value, quantity=executed_qty,
            entry_price=avg_price, stop_price=stop_price, take_profit_price=take_price,
            stop_client_id=stop_client_id, take_client_id=take_client_id,
            stop_algo_id=stop.get("algoId"), take_algo_id=take.get("algoId"),
            state="PROTECTED", payload=result,
            entry_client_order_id=client_order_id,
        )
        self.store.add_event("POSITION_PROTECTED", result, signal.symbol)

        # RESULT order responses may not contain individual fills; persist actual account trades.
        order_id = entry.get("orderId")
        if order_id is None:
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "FILL_LEDGER_INCOMPLETE",
                {"reason": "Filled entry response did not contain orderId",
                 "position_is_protected": True, "manual_review_required": True},
                signal.symbol,
            )
            raise RuntimeError("Position protected but fill ledger cannot be reconciled without orderId")
        try:
            await self._ledger(signal.symbol, client_order_id, order_id, executed_qty)
        except Exception as exc:
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "FILL_LEDGER_INCOMPLETE",
                {"order_id": order_id, "error": str(exc),
                 "position_is_protected": True, "manual_review_required": True},
                signal.symbol,
            )
            raise
        self.store.set_order_recovery_stage(client_order_id, "PROTECTED")
        return result

    async def _recover_pending_entries(self) -> bool:
        """Resolve durable SUBMITTING/UNKNOWN/PROTECTION_PENDING intents before new entries."""
        terminal = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
        open_states = {"NEW", "PARTIALLY_FILLED"}
        for order in self.store.pending_entry_orders():
            client_id = str(order["client_order_id"])
            symbol = str(order["symbol"])
            stage = order.get("payload", {}).get("_recovery", {}).get("stage")
            if stage == "PREPARING":
                self.store.release_prepared_entry(client_id)
                continue
            try:
                remote = await self.client.get_order_by_client_id(symbol, client_id)
            except Exception as exc:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PENDING_ENTRY_LOOKUP_FAILED",
                    {"client_order_id": client_id, "error": str(exc), "manual_review_required": True},
                    symbol,
                )
                return False

            status = str(remote.get("status", "")).upper()
            minimum_qty = Decimal(str(order["executed_qty"]))
            if status in open_states:
                try:
                    observed = Decimal(str(remote["executedQty"]))
                    if not minimum_qty <= observed <= Decimal(str(order["quantity"])):
                        raise ValueError("Invalid open entry quantity")
                    minimum_qty = observed
                    self.store.upsert_order(
                        client_order_id=client_id, symbol=symbol, signal_id=order["signal_id"],
                        order_type="MARKET", side=order["side"], quantity=Decimal(order["quantity"]),
                        executed_qty=observed, average_price=Decimal(order["average_price"]),
                        status=status, payload=order["payload"],
                    )
                except (KeyError, ArithmeticError, ValueError):
                    self.store.set_state("trading_state", "HALTED")
                    return False
                self.store.set_order_recovery_stage(client_id, "CANCEL_REQUESTED")
                try:
                    await self.client.cancel_order(symbol, client_id)
                except Exception:
                    # The following query, not the cancel response, determines whether
                    # the unfilled remainder is terminal.
                    pass
                try:
                    remote = await self.client.get_order_by_client_id(symbol, client_id)
                except Exception as exc:
                    self.store.set_state("trading_state", "HALTED")
                    self.store.add_event(
                        "PENDING_ENTRY_CANCEL_UNCONFIRMED",
                        {"client_order_id": client_id, "error": str(exc), "manual_review_required": True},
                        symbol,
                    )
                    return False
                status = str(remote.get("status", "")).upper()

            if status not in terminal:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PENDING_ENTRY_REMAINDER_STILL_OPEN" if status in open_states else "PENDING_ENTRY_STATUS_UNKNOWN",
                    {"client_order_id": client_id, "status": status or "missing",
                     "manual_review_required": True},
                    symbol,
                )
                return False

            try:
                executed_qty = Decimal(str(remote["executedQty"]))
                requested = Decimal(str(order["quantity"]))
                if not minimum_qty <= executed_qty <= requested or (status == "FILLED" and executed_qty != requested):
                    raise ValueError("Inconsistent recovered quantity")
            except (ArithmeticError, KeyError, ValueError) as exc:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event("PENDING_ENTRY_QUANTITY_UNKNOWN",
                                     {"client_order_id": client_id, "error": str(exc)}, symbol)
                return False

            try:
                average_price = Decimal(str(remote.get("avgPrice", "0") or "0"))
                if average_price <= 0 and executed_qty > 0:
                    cumulative_quote = Decimal(str(remote.get("cumQuote", "0") or "0"))
                    if cumulative_quote > 0:
                        average_price = cumulative_quote / executed_qty
                signal_id = str(order["signal_id"])
                algo_ids = {f"apxs_{signal_id[:20]}", f"apxt_{signal_id[:20]}"}

                self.store.upsert_order(
                    client_order_id=client_id, symbol=symbol, signal_id=signal_id,
                    order_type="MARKET", side=str(order["side"]),
                    quantity=Decimal(str(order["quantity"])),
                    executed_qty=executed_qty, average_price=average_price,
                    status=status, payload=order.get("payload", {}),
                )

                if stage == "FILL_LEDGER_PENDING":
                    await self._ledger(symbol, client_id, remote["orderId"], executed_qty)
                    position = self.store.get_position(symbol)
                    protected = position and position["state"] == "PROTECTED" and position["stop_client_id"] in algo_ids
                    self.store.set_order_recovery_stage(client_id, "PROTECTED" if protected else "RESOLVED")
                    continue
                local_position = self.store.get_position(symbol)
                local_position_state = (
                    str(local_position.get("state", "")).upper() if local_position else ""
                )
                if local_position and local_position_state not in {"CLOSED", "CANCELED"}:
                    expected_side = "LONG" if str(order["side"]).upper() == "BUY" else "SHORT"
                    same_position = (
                        str(local_position.get("side", "")).upper() == expected_side
                        and abs(Decimal(str(local_position["quantity"])) - executed_qty)
                            <= Decimal("0.00000001")
                        and local_position.get("stop_client_id") == f"apxs_{signal_id[:20]}"
                        and local_position.get("take_client_id") == f"apxt_{signal_id[:20]}"
                    )
                    if not same_position:
                        self.store.set_state("trading_state", "HALTED")
                        self.store.set_order_recovery_stage(client_id, "MANUAL_REVIEW_REQUIRED")
                        self.store.add_event(
                            "PENDING_ENTRY_LOCAL_POSITION_MISMATCH",
                            {"client_order_id": client_id,
                             "local_position_side": local_position.get("side"),
                             "local_position_quantity": local_position.get("quantity"),
                             "local_stop_client_id": local_position.get("stop_client_id"),
                             "local_take_client_id": local_position.get("take_client_id"),
                             "manual_review_required": True},
                            symbol,
                        )
                        return False
                    if same_position:
                        active_orders = await self.client.open_algo_orders(symbol)
                        active_ids = {
                            str(item.get("clientAlgoId"))
                            for item in active_orders
                            if str(item.get("algoStatus", "")).upper() == "NEW"
                        }
                        if algo_ids.issubset(active_ids):
                            try:
                                order_id = remote.get("orderId")
                                if order_id is None:
                                    raise RuntimeError("Recovered entry response omitted orderId")
                                await self._ledger(symbol, client_id, order_id, executed_qty)
                            except Exception as fill_error:
                                self.store.set_state("trading_state", "HALTED")
                                self.store.set_order_recovery_stage(client_id, "FILL_LEDGER_PENDING")
                                self.store.add_event(
                                    "FILL_LEDGER_RECOVERY_REQUIRED",
                                    {"client_order_id": client_id, "error": str(fill_error),
                                     "position_is_protected": True, "manual_review_required": True},
                                    symbol,
                                )
                                return False
                            self.store.set_order_recovery_stage(client_id, "PROTECTED")
                            self.store.add_event(
                                "PENDING_ENTRY_PROTECTED_POSITION_VERIFIED",
                                {"client_order_id": client_id,
                                 "position_quantity": local_position["quantity"],
                                 "protection_client_ids": sorted(algo_ids),
                                 "fill_ledger_reconciled": True},
                                symbol,
                            )
                            continue

                amount = await self._verified_position_amount(
                    symbol, protection_client_ids=algo_ids
                )
            except Exception as exc:
                if status in terminal and stage != "FILL_LEDGER_PENDING":
                    self.store.set_order_recovery_stage(client_id, "MANUAL_REVIEW_REQUIRED")
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PENDING_ENTRY_POSITION_UNVERIFIED",
                    {"client_order_id": client_id, "error": str(exc), "manual_review_required": True},
                    symbol,
                )
                return False

            if executed_qty > 0:
                expected_sign = Decimal("1") if str(order["side"]).upper() == "BUY" else Decimal("-1")
                if amount != 0 and (
                    amount * expected_sign <= 0
                    or abs(abs(amount) - executed_qty) > Decimal("0.00000001")
                ):
                    self.store.set_state("trading_state", "HALTED")
                    self.store.set_order_recovery_stage(client_id, "MANUAL_REVIEW_REQUIRED")
                    self.store.add_event(
                        "PENDING_ENTRY_POSITION_MISMATCH",
                        {"client_order_id": client_id, "executed_qty": executed_qty,
                         "exchange_position_amt": amount, "manual_review_required": True},
                        symbol,
                    )
                    return False
            elif amount != 0:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "UNTRACKED_POSITION_WITHOUT_ENTRY_FILL",
                    {"client_order_id": client_id, "exchange_position_amt": amount,
                     "manual_review_required": True},
                    symbol,
                )
                return False

            closed = amount == 0
            if amount != 0:
                exit_side = "SELL" if amount > 0 else "BUY"
                try:
                    await self._verify_open_entry(symbol, client_id, remote["orderId"], order["side"], amount)
                    closed = await self._emergency_close_and_verify(
                        symbol, exit_side, abs(amount), f"apxr_{signal_id[:20]}", algo_ids
                    )
                except Exception as exc:
                    self.store.add_event(
                        "PENDING_ENTRY_EMERGENCY_CLOSE_FAILED",
                        {"client_order_id": client_id, "error": str(exc),
                         "manual_review_required": True},
                        symbol,
                    )
                    closed = False

            if not closed:
                self.store.set_state("trading_state", "HALTED")
                self.store.set_order_recovery_stage(client_id, "MANUAL_REVIEW_REQUIRED")
                self.store.add_event(
                    "PENDING_ENTRY_RECOVERY_INCOMPLETE",
                    {"client_order_id": client_id, "exchange_position_amt": amount,
                     "emergency_close_verified": closed,
                     "manual_review_required": True},
                    symbol,
                )
                return False

            if executed_qty > 0:
                self.store.set_order_recovery_stage(client_id, "FILL_LEDGER_PENDING")
                try:
                    await self._ledger(symbol, client_id, remote["orderId"], executed_qty)
                except Exception:
                    self.store.set_state("trading_state", "HALTED")
                    return False
            self.store.set_order_recovery_stage(client_id, "RESOLVED_BY_RECOVERY_CLOSE")
            self.store.add_event(
                "PENDING_ENTRY_RECOVERED",
                {"client_order_id": client_id, "exchange_status": status,
                 "executed_qty": executed_qty, "position_flat_verified": True},
                symbol,
            )
        return True

    async def reconcile(self) -> bool:
        """Fail closed if exchange positions and locally protected positions disagree."""
        if not await self._recover_pending_entries():
            return False
        broker_rows = await self.client.positions()
        if any("positionAmt" not in row for row in broker_rows):
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "POSITION_RECONCILIATION_DATA_MISSING",
                {"reason": "Binance position row omitted positionAmt", "manual_review_required": True},
            )
            return False
        broker_positions = [
            row for row in broker_rows if Decimal(str(row["positionAmt"])) != Decimal("0")
        ]
        local_positions = self.store.open_positions()
        report = reconcile_positions(local_positions, broker_positions)

        for symbol in report.local_only:
            local = self.store.get_position(symbol)
            try:
                protection_ids = (
                    {local["stop_client_id"], local["take_client_id"]} if local else None
                )
                amount = await self._verified_position_amount(
                    symbol, protection_client_ids=protection_ids
                )
                if amount != 0:
                    raise RuntimeError(f"Exchange position is not flat for {symbol}")
            except Exception as exc:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "LOCAL_POSITION_CLOSE_UNVERIFIED",
                    {"error": str(exc), "manual_review_required": True},
                    symbol,
                )
                return False
            self.store.close_position(symbol, "position_absent_on_exchange_during_reconciliation")
            self.store.add_event("POSITION_CLOSED_RECONCILED", {}, symbol)

        # A position may have closed on the exchange while one of its
        # closePosition Algo orders remains open. Sweep bot-owned protective
        # orders on flat symbols before allowing any new entry.
        open_symbols = {str(row["symbol"]) for row in broker_positions}
        for symbol in sorted(self.store.tracked_symbols() - open_symbols):
            try:
                algo_orders = await self.client.open_algo_orders(symbol)
                orphan_ids = {
                    str(row.get("clientAlgoId"))
                    for row in algo_orders
                    if str(row.get("algoStatus", "")).upper() == "NEW"
                    and str(row.get("clientAlgoId", "")).startswith(("apxs_", "apxt_"))
                }
                if orphan_ids and await self._verified_position_amount(symbol, protection_client_ids=orphan_ids) != 0:
                    raise RuntimeError("Cannot clean up protection on an open position")
            except Exception as exc:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "ORPHAN_PROTECTION_CLEANUP_FAILED",
                    {"error": str(exc), "manual_review_required": True},
                    symbol,
                )
                return False

        if report.broker_only or report.mismatched:
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "POSITION_RECONCILIATION_MISMATCH",
                {"broker_only": report.broker_only, "mismatched": report.mismatched,
                 "manual_review_required": True},
            )
            return False

        checks: list[bool] = []
        for symbol in sorted({str(row["symbol"]) for row in broker_positions}):
            local = self.store.get_position(symbol)
            if local is None:
                checks.append(False)
                continue
            algo_orders = await self.client.open_algo_orders(symbol)
            active_ids = {
                str(item.get("clientAlgoId"))
                for item in algo_orders
                if str(item.get("algoStatus", "")).upper() == "NEW"
            }
            protected = local["stop_client_id"] in active_ids and local["take_client_id"] in active_ids
            row = next(row for row in broker_positions if row["symbol"] == symbol)
            mark = Decimal(str(row["markPrice"]))
            if not mark.is_finite() or mark <= 0:
                raise ValueError("Invalid mark for stop verification")
            stop_price = Decimal(str(local["stop_price"]))
            crossed = mark <= stop_price if local["side"] == "LONG" else mark >= stop_price
            if crossed:
                self.store.set_state("trading_state", "HALTED")
                signal_id = local["payload"]["signal_id"]
                client_id = f"apx_{signal_id[:20]}"
                order = await self.client.get_order_by_client_id(symbol, client_id)
                amount = Decimal(str(row["positionAmt"]))
                ids = {local["stop_client_id"], local["take_client_id"]}
                await self._verify_open_entry(symbol, client_id, order["orderId"],
                                              "BUY" if amount > 0 else "SELL", amount)
                closed = await self._emergency_close_and_verify(
                    symbol, "SELL" if amount > 0 else "BUY", abs(amount), f"apxr_{signal_id[:20]}", ids
                )
                if closed:
                    self.store.close_position(symbol, "mark_crossed_protective_stop")
                self.store.add_event("STOP_CROSSED", {"flat_verified": closed, "manual_review_required": True}, symbol)
                return False
            checks.append(protected)
            if not protected:
                self.store.set_position_state(symbol, "UNPROTECTED")
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "PROTECTIVE_ORDER_MISSING",
                    {"stop_client_id": local["stop_client_id"], "take_client_id": local["take_client_id"],
                     "active_algo_client_ids": sorted(active_ids), "manual_review_required": True},
                    symbol,
                )
        ok = not report.broker_only and not report.mismatched and all(checks)
        if ok:
            self.store.add_event(
                "RECONCILIATION_OK",
                {"broker_positions": len(broker_positions),
                 "local_positions_before_reconcile": len(local_positions)},
            )
        return ok
