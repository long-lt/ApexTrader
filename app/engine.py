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
from app.models import Candle, TradingSignal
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
        self.execution = ExecutionService(client, store)

    async def scan_once(self) -> list[dict]:
        results: list[dict] = []
        if self.store.get_state("trading_state", "RUNNING") in {"PAUSED", "RISK_LOCKED", "HALTED"}:
            return results
        for symbol in self.settings.symbol_list:
            try:
                h1_raw, m15_raw, mark, book = await asyncio.gather(
                    self.client.klines(symbol, "1h", 260),
                    self.client.klines(symbol, "15m", 120),
                    self.client.mark_price(symbol),
                    self.client.book_ticker(symbol),
                )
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
                    symbol, parse_klines(h1_raw), parse_klines(m15_raw), mark, int(time.time() * 1000)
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

    async def _evaluate_and_execute(self, signal: TradingSignal) -> None:
        account, positions, info = await asyncio.gather(
            self.client.account(), self.client.positions(), self.client.exchange_info()
        )
        equity = Decimal(str(account.get("totalMarginBalance", "0")))
        available = Decimal(str(account.get("availableBalance", "0")))
        active = [p for p in positions if Decimal(str(p.get("positionAmt", "0"))) != 0]
        current_notional = sum((abs(Decimal(str(p.get("notional", "0")))) for p in active), Decimal("0"))
        same_symbol = any(p.get("symbol") == signal.symbol for p in active)
        filters = parse_symbol_filters(info, signal.symbol)
        # Reserve a full per-trade risk budget for every open position until a proper stop-risk ledger exists.
        current_total_risk = equity * Decimal(str(self.settings.risk_per_trade)) * len(active)
        now = datetime.now(timezone.utc)
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        week_start = day_start - timedelta(days=now.weekday())
        week_income, day_income = await asyncio.gather(
            self.client.income_history(int(week_start.timestamp() * 1000)),
            self.client.income_history(int(day_start.timestamp() * 1000)),
        )
        pnl_types = {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"}
        daily_pnl = sum(
            (Decimal(str(row.get("income", "0"))) for row in day_income if row.get("incomeType") in pnl_types),
            Decimal("0"),
        )
        weekly_pnl = sum(
            (Decimal(str(row.get("income", "0"))) for row in week_income if row.get("incomeType") in pnl_types),
            Decimal("0"),
        )
        unrealized = sum(
            (Decimal(str(position.get("unRealizedProfit", "0"))) for position in active), Decimal("0")
        )
        daily_pnl += unrealized
        weekly_pnl += unrealized
        previous_hwm = Decimal(self.store.get_state("high_water_equity", str(equity)))
        high_water = max(previous_hwm, equity)
        self.store.set_state("high_water_equity", str(high_water))
        # Round trigger prices to the exchange tick size in the conservative direction.
        if signal.side.value == "LONG":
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
        await self.execution.execute(signal, decision)

    async def run_forever(self) -> None:
        while True:
            await self.scan_once()
            await asyncio.sleep(self.settings.poll_seconds)
