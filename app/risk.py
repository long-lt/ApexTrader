from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR

from app.models import RiskDecision, SymbolFilters, TradingSignal


@dataclass(frozen=True, slots=True)
class RiskLimits:
    risk_per_trade: Decimal = Decimal("0.0025")
    max_total_risk: Decimal = Decimal("0.005")
    max_daily_loss: Decimal = Decimal("0.015")
    max_weekly_loss: Decimal = Decimal("0.03")
    max_drawdown: Decimal = Decimal("0.08")
    max_open_positions: int = 2
    max_symbol_notional_equity: Decimal = Decimal("0.20")
    max_total_notional_equity: Decimal = Decimal("0.40")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def round_to_tick(value: Decimal, tick: Decimal, *, round_up: bool) -> Decimal:
    if tick <= 0:
        raise ValueError("tick must be positive")
    mode = ROUND_CEILING if round_up else ROUND_FLOOR
    return (value / tick).to_integral_value(rounding=mode) * tick


def parse_symbol_filters(exchange_info: dict, symbol: str) -> SymbolFilters:
    row = next((item for item in exchange_info.get("symbols", []) if item.get("symbol") == symbol), None)
    if row is None:
        raise ValueError(f"Symbol {symbol} is not listed by Binance")
    filters = {item["filterType"]: item for item in row.get("filters", [])}
    lot = filters.get("MARKET_LOT_SIZE") or filters.get("LOT_SIZE")
    price = filters.get("PRICE_FILTER")
    notional = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL")
    if not lot or not price:
        raise ValueError(f"Missing required filters for {symbol}")
    min_notional = Decimal(str(notional.get("notional", notional.get("minNotional", "0")))) if notional else Decimal("0")
    return SymbolFilters(
        tick_size=Decimal(str(price["tickSize"])),
        step_size=Decimal(str(lot["stepSize"])),
        min_qty=Decimal(str(lot["minQty"])),
        min_notional=min_notional,
        max_qty=Decimal(str(lot.get("maxQty", "Infinity"))),
    )


class RiskManager:
    def __init__(self, limits: RiskLimits | None = None) -> None:
        self.limits = limits or RiskLimits()

    def approve(
        self,
        signal: TradingSignal,
        *,
        equity: Decimal,
        available_balance: Decimal,
        leverage: int,
        daily_pnl: Decimal,
        weekly_pnl: Decimal,
        high_water_equity: Decimal,
        open_positions: int,
        current_total_notional: Decimal,
        current_total_risk: Decimal,
        symbol_has_position: bool,
        filters: SymbolFilters,
    ) -> RiskDecision:
        if equity <= 0 or signal.reference_price <= 0:
            return RiskDecision(False, "Equity and reference price must be positive")
        if daily_pnl <= -(equity * self.limits.max_daily_loss):
            return RiskDecision(False, "Daily loss limit reached")
        if weekly_pnl <= -(equity * self.limits.max_weekly_loss):
            return RiskDecision(False, "Weekly loss limit reached")
        if high_water_equity > 0 and (high_water_equity - equity) / high_water_equity >= self.limits.max_drawdown:
            return RiskDecision(False, "Maximum drawdown reached")
        if open_positions >= self.limits.max_open_positions:
            return RiskDecision(False, "Maximum open positions reached")
        if symbol_has_position:
            return RiskDecision(False, "A position already exists for this symbol")
        stop_distance = abs(signal.reference_price - signal.stop_price)
        if stop_distance <= 0:
            return RiskDecision(False, "Invalid stop distance")
        if filters.tick_size <= 0:
            return RiskDecision(False, "Exchange tick size is invalid")
        # Reserve one adverse tick for stop rounding after the actual fill.
        conservative_stop_distance = stop_distance + filters.tick_size
        risk_budget = equity * self.limits.risk_per_trade
        remaining_risk = equity * self.limits.max_total_risk - current_total_risk
        risk_budget = min(risk_budget, remaining_risk)
        if risk_budget <= 0:
            return RiskDecision(False, "Total open risk limit reached")
        qty_by_risk = risk_budget / conservative_stop_distance
        symbol_notional_cap = equity * self.limits.max_symbol_notional_equity
        total_notional_remaining = equity * self.limits.max_total_notional_equity - current_total_notional
        notional_cap = min(symbol_notional_cap, total_notional_remaining)
        if notional_cap <= 0:
            return RiskDecision(False, "Total notional limit reached")
        qty_by_notional = notional_cap / signal.reference_price
        if filters.max_qty <= 0:
            return RiskDecision(False, "Exchange maximum quantity filter is invalid")
        quantity = floor_to_step(
            min(qty_by_risk, qty_by_notional, filters.max_qty), filters.step_size
        )
        notional = quantity * signal.reference_price
        actual_risk = quantity * conservative_stop_distance
        if quantity < filters.min_qty:
            return RiskDecision(False, "Quantity is below exchange minimum")
        if notional < filters.min_notional:
            return RiskDecision(False, "Notional is below exchange minimum")
        if actual_risk > risk_budget:
            return RiskDecision(False, "Rounded quantity exceeds risk budget")
        initial_margin = notional / Decimal(leverage)
        if initial_margin > available_balance:
            return RiskDecision(False, "Insufficient available balance for initial margin")
        return RiskDecision(True, "Approved", quantity, actual_risk, notional)
