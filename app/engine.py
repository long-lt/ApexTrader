from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.binance import BinanceFuturesClient
from app.config import Settings
from app.execution import ExecutionService
from app.models import Candle, Side, TradingSignal
from app.market.derivatives import build_derivatives_snapshot
from app.perpetual_risk import (
    MaintenanceSchedule,
    PerpetualRiskEngine,
    cross_margin_health,
    evaluate_isolated_position,
)
from app.reconciliation import reconcile_positions
from app.risk import RiskLimits, RiskManager, parse_symbol_filters, round_to_tick
from app.storage import Store
from app.strategy import HybridStrategy

logger = logging.getLogger(__name__)


def parse_klines(rows: list[list]) -> list[Candle]:
    return [
        Candle(int(r[0]), Decimal(str(r[1])), Decimal(str(r[2])), Decimal(str(r[3])),
               Decimal(str(r[4])), Decimal(str(r[5])), int(r[6]))
        for r in rows
    ]


class TradingEngine:
    def __init__(self, settings: Settings, client: BinanceFuturesClient, store: Store) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.strategy = HybridStrategy(Decimal(str(settings.max_stop_distance_pct)))
        self.risk = RiskManager(
            RiskLimits(
                risk_per_trade=Decimal(str(settings.risk_per_trade)),
                max_total_risk=Decimal(str(settings.max_total_risk)),
                max_daily_loss=Decimal(str(settings.max_daily_loss)),
                max_weekly_loss=Decimal(str(settings.max_weekly_loss)),
                max_drawdown=Decimal(str(settings.max_drawdown)),
                max_open_positions=settings.max_open_positions,
                max_symbol_notional_equity=Decimal(str(settings.max_symbol_notional_equity)),
                max_total_notional_equity=Decimal(str(settings.max_total_notional_equity)),
            )
        )
        self.entry_lock = asyncio.Lock()
        self.stop_event = asyncio.Event()
        self.execution = ExecutionService(client, store, stop_event=self.stop_event)

    async def scan_once(self) -> list[dict]:
        results: list[dict] = []
        if self.store.get_state("trading_state", "RUNNING") in {"PAUSED", "RISK_LOCKED", "HALTED"}:
            return results
        for symbol in self.settings.symbol_list:
            if self.stop_event.is_set() or self.store.get_state(
                "trading_state", "RUNNING"
            ) in {"PAUSED", "RISK_LOCKED", "HALTED"}:
                break
            try:
                h1_raw, m15_raw, derivatives_raw, book = await asyncio.gather(
                    self.client.klines(symbol, "1h", 260),
                    self.client.klines(symbol, "15m", 120),
                    self.client.derivatives_market_data(symbol),
                    self.client.book_ticker(symbol),
                )
                snapshot = build_derivatives_snapshot(
                    symbol,
                    derivatives_raw["premium_index"],
                    derivatives_raw["open_interest"],
                    derivatives_raw["open_interest_history"],
                    observed_at_ms=int(time.time() * 1000),
                )
                self.store.save_derivatives_snapshot(snapshot)
                mark = Decimal(snapshot["mark_price"])
                bid = Decimal(str(book.get("bidPrice", "0")))
                ask = Decimal(str(book.get("askPrice", "0")))
                if bid <= 0 or ask <= bid:
                    self.store.add_event("MARKET_DATA_REJECTED", {"reason": "invalid best bid/ask"}, symbol)
                    continue
                spread_bps = ((ask - bid) / ((ask + bid) / Decimal("2"))) * Decimal("10000")
                if spread_bps > Decimal(str(self.settings.max_spread_bps)):
                    self.store.add_event("MARKET_DATA_REJECTED", {"reason": "spread too wide", "spread_bps": spread_bps}, symbol)
                    continue
                signal = self.strategy.evaluate(
                    symbol, parse_klines(h1_raw), parse_klines(m15_raw), mark,
                    int(time.time() * 1000),
                    mark_source_time_ms=int(snapshot["source_time_ms"]),
                )
                if not signal:
                    continue
                if not self.store.reserve_signal(signal.signal_id, symbol):
                    continue
                event = {
                    "signal_id": signal.signal_id,
                    "symbol": symbol,
                    "side": signal.side.value,
                    "entry": signal.reference_price,
                    "stop": signal.stop_price,
                    "take_profit": signal.take_profit_price,
                    "spread_bps": spread_bps,
                    "reason": signal.reason,
                }
                self.store.add_event("SIGNAL", event, symbol)
                results.append(event)
                if self.settings.orders_allowed:
                    await self._evaluate_and_execute(signal)
            except Exception:
                logger.exception("Scan failed for %s", symbol)
                self.store.add_event("SCAN_ERROR", {"symbol": symbol}, symbol)
        return results

    @staticmethod
    def _positions_signature(rows: list[dict]) -> tuple[tuple[str, ...], ...]:
        """Stable exposure identity, excluding mark price and unrealized PnL noise."""
        signature = []
        for row in rows:
            amount = Decimal(str(row.get("positionAmt", "0")))
            if amount == 0:
                continue
            signature.append(tuple(
                str(row.get(key, ""))
                for key in (
                    "symbol", "positionAmt", "entryPrice", "isolatedWallet",
                    "isolatedMargin", "positionSide", "breakEvenPrice",
                )
            ))
        return tuple(sorted(signature))

    async def _evaluate_and_execute(self, signal: TradingSignal) -> None:
        account, positions, info = await asyncio.gather(
            self.client.account(), self.client.positions(), self.client.exchange_info()
        )
        equity = Decimal(str(account.get("totalMarginBalance", "0")))
        available = Decimal(str(account.get("availableBalance", "0")))
        if any("positionAmt" not in position for position in positions):
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "RISK_REJECTED",
                {"reason": "Binance position response omitted positionAmt",
                 "manual_review_required": True},
                signal.symbol,
            )
            return
        active = [p for p in positions if Decimal(str(p["positionAmt"])) != 0]
        local_active = self.store.open_positions()
        report = reconcile_positions(local_active, active)
        if not report.consistent:
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "RISK_REJECTED",
                {"reason": "Local/exchange positions differ by symbol, side or quantity",
                 "broker_only": report.broker_only, "local_only": report.local_only,
                 "mismatched": report.mismatched},
                signal.symbol,
            )
            return

        for position in active:
            required = {"markPrice", "entryPrice", "unRealizedProfit"}
            if required.difference(position):
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "POSITION_RISK_DATA_MISSING",
                    {"symbol": position.get("symbol"),
                     "missing_fields": sorted(required.difference(position)),
                     "manual_review_required": True},
                    str(position.get("symbol", signal.symbol)),
                )
                return
        current_notional = sum(
            (
                abs(Decimal(str(p["positionAmt"])) * Decimal(str(p["markPrice"])))
                for p in active
            ),
            Decimal("0"),
        )
        same_symbol = any(p.get("symbol") == signal.symbol for p in active)
        filters = parse_symbol_filters(info, signal.symbol)
        current_total_risk = self.store.total_open_stop_risk()

        now = datetime.now(timezone.utc)
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        week_start = day_start - timedelta(days=now.weekday())
        week_income = await self.client.income_history(
            int(week_start.timestamp() * 1000), int(now.timestamp() * 1000)
        )
        day_start_ms = int(day_start.timestamp() * 1000)
        day_income = [row for row in week_income if int(row["time"]) >= day_start_ms]
        pnl_types = {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"}
        # Re-snapshot after income-history awaits so positions closed during
        # that interval cannot contribute stale unrealized PnL to the loss gates.
        account_after, positions_after = await asyncio.gather(
            self.client.account(), self.client.positions()
        )
        if any("positionAmt" not in row for row in positions_after):
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "PNL_SNAPSHOT_INCONSISTENT",
                {"reason": "Position response omitted positionAmt after income-history read",
                 "manual_review_required": True},
                signal.symbol,
            )
            return
        active_after = [row for row in positions_after if Decimal(str(row["positionAmt"])) != 0]
        if self._positions_signature(active_after) != self._positions_signature(active):
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "PNL_SNAPSHOT_INCONSISTENT",
                {"reason": "Exchange exposure changed while income history was being read",
                 "before": self._positions_signature(active),
                 "after": self._positions_signature(active_after),
                 "manual_review_required": True},
                signal.symbol,
            )
            return
        local_after = self.store.open_positions()
        stable_report = reconcile_positions(local_after, active_after)
        if not stable_report.consistent:
            self.store.set_state("trading_state", "HALTED")
            self.store.add_event(
                "PNL_SNAPSHOT_INCONSISTENT",
                {"reason": "Local/exchange positions changed during PnL snapshot",
                 "broker_only": stable_report.broker_only,
                 "local_only": stable_report.local_only,
                 "mismatched": stable_report.mismatched,
                 "manual_review_required": True},
                signal.symbol,
            )
            return
        for position in active_after:
            required = {"markPrice", "entryPrice", "unRealizedProfit"}
            if required.difference(position):
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "POSITION_RISK_DATA_MISSING",
                    {"symbol": position.get("symbol"),
                     "missing_fields": sorted(required.difference(position)),
                     "manual_review_required": True},
                    str(position.get("symbol", signal.symbol)),
                )
                return

        account = account_after
        positions = positions_after
        active = active_after
        equity = Decimal(str(account.get("totalMarginBalance", "0")))
        available = Decimal(str(account.get("availableBalance", "0")))
        current_notional = sum(
            (abs(Decimal(str(p["positionAmt"])) * Decimal(str(p["markPrice"]))) for p in active),
            Decimal("0"),
        )
        same_symbol = any(p.get("symbol") == signal.symbol for p in active)
        current_total_risk = self.store.total_open_stop_risk()

        daily_pnl = sum(
            (Decimal(str(row["income"])) for row in day_income if row.get("incomeType") in pnl_types),
            Decimal("0"),
        )
        weekly_pnl = sum(
            (Decimal(str(row["income"])) for row in week_income if row.get("incomeType") in pnl_types),
            Decimal("0"),
        )
        unrealized = sum(
            (Decimal(str(position.get("unRealizedProfit", "0"))) for position in active),
            Decimal("0"),
        )
        daily_pnl += unrealized
        weekly_pnl += unrealized
        previous_hwm = Decimal(self.store.get_state("high_water_equity", str(equity)))
        high_water = max(previous_hwm, equity)
        self.store.set_state("high_water_equity", str(high_water))

        symbols_to_check = sorted({signal.symbol, *(str(p["symbol"]) for p in active)})
        bracket_payloads = await asyncio.gather(
            *(self.client.leverage_brackets(symbol) for symbol in symbols_to_check)
        )
        schedules = {
            symbol: MaintenanceSchedule.from_binance(payload, symbol)
            for symbol, payload in zip(symbols_to_check, bracket_payloads, strict=True)
        }
        cross_positions: list[tuple[Decimal, MaintenanceSchedule]] = []
        for position in active:
            symbol = str(position["symbol"])
            amount = Decimal(str(position.get("positionAmt", "0")))
            mark = Decimal(str(position.get("markPrice", "0")))
            entry = Decimal(str(position.get("entryPrice", "0")))
            notional = abs(amount * mark)
            # Margin mode comes from our persisted, successful prepare_symbol action.
            # Missing mode must not silently become Cross Margin.
            margin_mode = self.store.get_state(f"margin_mode:{symbol}", "").upper()
            if margin_mode == "ISOLATED":
                isolated_wallet_value = position.get("isolatedWallet")
                if isolated_wallet_value in (None, ""):
                    isolated_wallet_value = position.get("isolatedMargin")
                if isolated_wallet_value in (None, "") or mark <= 0 or entry <= 0:
                    self.store.set_state("trading_state", "HALTED")
                    self.store.add_event(
                        "MARGIN_DATA_MISSING",
                        {"reason": "Cannot verify configured isolated position margin",
                         "position": position, "manual_review_required": True},
                        symbol,
                    )
                    return
                isolated_wallet = Decimal(str(isolated_wallet_value))
                if isolated_wallet <= 0:
                    self.store.set_state("trading_state", "HALTED")
                    self.store.add_event(
                        "MARGIN_DATA_MISSING",
                        {"reason": "Isolated wallet balance is non-positive",
                         "position": position, "manual_review_required": True},
                        symbol,
                    )
                    return
                position_side = Side.LONG if amount > 0 else Side.SHORT
                position_risk = evaluate_isolated_position(
                    symbol=symbol, side=position_side, quantity=abs(amount),
                    entry_price=entry, mark_price=mark, isolated_wallet=isolated_wallet,
                    schedule=schedules[symbol],
                )
                if position_risk.margin_ratio >= Decimal("0.80") or position_risk.liquidation_distance_pct <= Decimal("0.03"):
                    self.store.set_state("trading_state", "RISK_LOCKED")
                    self.store.add_event(
                        "PERPETUAL_MARGIN_WARNING",
                        {"margin_ratio": position_risk.margin_ratio,
                         "estimated_liquidation_price": position_risk.estimated_liquidation_price,
                         "liquidation_distance_pct": position_risk.liquidation_distance_pct},
                        symbol,
                    )
                    return
            elif margin_mode == "CROSSED":
                cross_positions.append((notional, schedules[symbol]))
            else:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "MARGIN_MODE_UNKNOWN",
                    {"symbol": symbol, "configured_mode": margin_mode or None,
                     "manual_review_required": True},
                    symbol,
                )
                return

        if cross_positions:
            cross_wallet = account.get("totalCrossWalletBalance")
            cross_unrealized = account.get("totalCrossUnPnl")
            if cross_wallet is None or cross_unrealized is None:
                self.store.set_state("trading_state", "HALTED")
                self.store.add_event(
                    "CROSS_MARGIN_BALANCE_MISSING",
                    {"reason": "Account response omitted totalCrossWalletBalance or totalCrossUnPnl",
                     "manual_review_required": True},
                    signal.symbol,
                )
                return
            cross_margin_balance = Decimal(str(cross_wallet)) + Decimal(str(cross_unrealized))
            maintenance, margin_ratio = cross_margin_health(
                margin_balance=cross_margin_balance, positions=cross_positions
            )
            if margin_ratio >= Decimal("0.75"):
                self.store.set_state("trading_state", "RISK_LOCKED")
                self.store.add_event(
                    "CROSS_MARGIN_WARNING",
                    {"cross_margin_balance": cross_margin_balance,
                     "maintenance_margin": maintenance, "margin_ratio": margin_ratio},
                    signal.symbol,
                )
                return

        if signal.side is Side.LONG:
            signal = replace(
                signal,
                stop_price=round_to_tick(signal.stop_price, filters.tick_size, round_up=False),
                take_profit_price=round_to_tick(signal.take_profit_price, filters.tick_size, round_up=True),
            )
        else:
            signal = replace(
                signal,
                stop_price=round_to_tick(signal.stop_price, filters.tick_size, round_up=True),
                take_profit_price=round_to_tick(signal.take_profit_price, filters.tick_size, round_up=False),
            )
        decision = self.risk.approve(
            signal,
            equity=equity,
            available_balance=available,
            leverage=self.settings.leverage,
            daily_pnl=daily_pnl,
            weekly_pnl=weekly_pnl,
            high_water_equity=high_water,
            open_positions=len(active),
            current_total_notional=current_notional,
            current_total_risk=current_total_risk,
            symbol_has_position=same_symbol,
            filters=filters,
        )
        if not decision.approved:
            self.store.add_event(
                "RISK_REJECTED", {"reason": decision.reason, "available_balance": available}, signal.symbol
            )
            if "loss limit" in decision.reason.lower() or "drawdown" in decision.reason.lower():
                self.store.set_state("trading_state", "RISK_LOCKED")
            return

        margin_decision = PerpetualRiskEngine(schedules[signal.symbol]).validate_new_position(
            side=signal.side,
            quantity=decision.quantity,
            entry_price=signal.reference_price,
            stop_price=signal.stop_price,
            leverage=self.settings.leverage,
        )
        if not margin_decision.approved:
            self.store.add_event(
                "RISK_REJECTED",
                {"reason": margin_decision.reason, "perpetual_risk": margin_decision.risk},
                signal.symbol,
            )
            return
        self.store.add_event(
            "PERPETUAL_RISK_APPROVED",
            {"estimated_liquidation_price": margin_decision.risk.estimated_liquidation_price,
             "liquidation_distance_pct": margin_decision.risk.liquidation_distance_pct,
             "maintenance_margin": margin_decision.risk.maintenance_margin},
            signal.symbol,
        )
        # Synchronize the final state check with Telegram pause/kill commands.
        # The lock is held until the entry is either rejected or fully protected.
        async with self.entry_lock:
            state = self.store.get_state("trading_state", "RUNNING")
            if self.stop_event.is_set() or state in {"PAUSED", "RISK_LOCKED", "HALTED"}:
                self.store.add_event(
                    "ENTRY_SUPPRESSED",
                    {"reason": "Trading state changed before order submission", "state": state},
                    signal.symbol,
                )
                return
            await self.execution.execute(signal, decision)

    async def request_stop(self) -> None:
        """Stop this process without persisting a user-requested PAUSED state."""
        self.stop_event.set()
        async with self.entry_lock:
            pass  # Drain the active entry before closing its client.

    async def run_forever(self) -> None:
        try:
            await self._run_loop()
        finally:
            # A failed lookup or local write may have outlived the active entry.
            # Keep the client available for a final attempt to resolve that intent.
            if self.settings.orders_allowed and self.store.pending_entry_orders():
                if not await self.execution.reconcile():
                    logger.critical("Shutdown reconciliation incomplete; manual intervention required")

    async def _run_loop(self) -> None:
        while not self.stop_event.is_set():
            ready = True
            if self.settings.orders_allowed:
                try:
                    ready = await self.execution.reconcile() and not self.execution.storage_failed
                    account = await self.client.account()
                    equity = Decimal(str(account["totalMarginBalance"]))
                    previous = Decimal(self.store.get_state("high_water_equity", str(equity)))
                    self.store.set_state("high_water_equity", str(max(previous, equity)))
                except Exception:
                    ready = False
                    logger.exception("Exchange reconciliation failed; locking new entries")
                    self.store.set_state("trading_state", "HALTED")
                    self.store.add_event("RECONCILIATION_ERROR", {"manual_review_required": True})
            if ready and not self.stop_event.is_set():
                await self.scan_once()
            if not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self.stop_event.wait(), timeout=self.settings.poll_seconds
                    )
                except TimeoutError:
                    pass
