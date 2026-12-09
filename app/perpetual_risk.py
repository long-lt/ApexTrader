from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable

from app.models import Side


ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class MaintenanceBracket:
    notional_floor: Decimal
    notional_cap: Decimal
    maintenance_rate: Decimal
    cumulative: Decimal
    max_leverage: int

    def __post_init__(self) -> None:
        if self.notional_floor < ZERO or self.notional_cap <= self.notional_floor:
            raise ValueError("Invalid maintenance bracket notional range")
        if not ZERO <= self.maintenance_rate < Decimal("1"):
            raise ValueError("Maintenance rate must be in [0, 1)")
        if (
            self.cumulative < ZERO
            or self.cumulative > self.notional_floor * self.maintenance_rate
            or self.max_leverage < 1
        ):
            raise ValueError("Invalid cumulative maintenance amount or leverage")

    def maintenance_margin(self, notional: Decimal) -> Decimal:
        if notional < ZERO:
            raise ValueError("Notional cannot be negative")
        return max(ZERO, notional * self.maintenance_rate - self.cumulative)


@dataclass(frozen=True, slots=True)
class MaintenanceSchedule:
    symbol: str
    brackets: tuple[MaintenanceBracket, ...]

    def __post_init__(self) -> None:
        if not self.brackets or self.brackets[0].notional_floor != ZERO:
            raise ValueError("Maintenance schedule must start at zero")
        for left, right in zip(self.brackets, self.brackets[1:]):
            boundary = right.notional_floor
            if left.notional_cap != boundary or left.maintenance_margin(boundary) != right.maintenance_margin(boundary):
                raise ValueError("Discontinuous maintenance schedule")

    @classmethod
    def from_binance(cls, payload: Any, symbol: str) -> "MaintenanceSchedule":
        rows = payload if isinstance(payload, list) else [payload]
        row = next((item for item in rows if item.get("symbol") == symbol), None)
        if row is None:
            raise ValueError(f"Binance did not return leverage brackets for {symbol}")
        brackets = tuple(
            MaintenanceBracket(
                notional_floor=Decimal(str(item["notionalFloor"])),
                notional_cap=Decimal(str(item["notionalCap"])),
                maintenance_rate=Decimal(str(item["maintMarginRatio"])),
                cumulative=Decimal(str(item.get("cum", "0"))),
                max_leverage=int(item["initialLeverage"]),
            )
            for item in row.get("brackets", [])
        )
        if not brackets:
            raise ValueError(f"Empty maintenance schedule for {symbol}")
        return cls(symbol=symbol, brackets=tuple(sorted(brackets, key=lambda item: item.notional_floor)))

    def bracket_for(self, notional: Decimal) -> MaintenanceBracket:
        if notional <= ZERO:
            raise ValueError("Notional must be positive")
        for bracket in self.brackets:
            if bracket.notional_floor <= notional <= bracket.notional_cap:
                return bracket
        raise ValueError(f"Notional {notional} is outside {self.symbol} maintenance brackets")

    def maintenance_margin(self, notional: Decimal) -> Decimal:
        return self.bracket_for(notional).maintenance_margin(notional)

    def liquidation_price(
        self,
        *,
        side: Side,
        quantity: Decimal,
        entry_price: Decimal,
        isolated_wallet: Decimal,
    ) -> Decimal:
        """Solve maintenance equality per tier and accept only a self-consistent tier."""
        if quantity <= ZERO or entry_price <= ZERO or isolated_wallet < ZERO:
            raise ValueError("Invalid quantity, entry price, or isolated wallet")
        if side is Side.LONG and isolated_wallet >= quantity * entry_price:
            self.bracket_for(quantity * entry_price)
            return ZERO
        for bracket in self.brackets:
            if side is Side.LONG:
                denominator = quantity * (Decimal("1") - bracket.maintenance_rate)
                candidate = (
                    quantity * entry_price - isolated_wallet - bracket.cumulative
                ) / denominator
            else:
                denominator = quantity * (Decimal("1") + bracket.maintenance_rate)
                candidate = (
                    isolated_wallet + quantity * entry_price + bracket.cumulative
                ) / denominator
            if candidate <= ZERO:
                continue
            candidate_notional = quantity * candidate
            if bracket.notional_floor <= candidate_notional <= bracket.notional_cap:
                return candidate
        raise ValueError(
            f"No self-consistent liquidation bracket found for {self.symbol}"
        )


@dataclass(frozen=True, slots=True)
class PositionRisk:
    symbol: str
    side: Side
    notional: Decimal
    maintenance_margin: Decimal
    isolated_equity: Decimal
    margin_ratio: Decimal
    estimated_liquidation_price: Decimal
    liquidation_distance_pct: Decimal


def evaluate_isolated_position(
    *,
    symbol: str,
    side: Side,
    quantity: Decimal,
    entry_price: Decimal,
    mark_price: Decimal,
    isolated_wallet: Decimal,
    schedule: MaintenanceSchedule,
) -> PositionRisk:
    """Estimate isolated liquidation using Binance's symbol maintenance bracket.

    This is a transparent approximation. Exchange liquidation also depends on
    fees, funding, close-out rules, and account-specific adjustments.
    """
    if quantity <= ZERO or entry_price <= ZERO or mark_price <= ZERO or isolated_wallet < ZERO:
        raise ValueError("Position quantity/prices must be positive and isolated wallet non-negative")
    notional = quantity * mark_price
    bracket = schedule.bracket_for(notional)
    maintenance = bracket.maintenance_margin(notional)
    equity = isolated_wallet + (quantity * (mark_price - entry_price) if side is Side.LONG
                                else quantity * (entry_price - mark_price))
    ratio = maintenance / equity if equity > ZERO else Decimal("Infinity")

    liquidation = schedule.liquidation_price(
        side=side, quantity=quantity, entry_price=entry_price, isolated_wallet=isolated_wallet
    )
    if side is Side.LONG:
        distance = (mark_price - liquidation) / mark_price
    else:
        distance = (liquidation - mark_price) / mark_price

    return PositionRisk(
        symbol=symbol,
        side=side,
        notional=notional,
        maintenance_margin=maintenance,
        isolated_equity=equity,
        margin_ratio=ratio,
        estimated_liquidation_price=max(ZERO, liquidation),
        liquidation_distance_pct=distance,
    )


@dataclass(frozen=True, slots=True)
class EntryMarginDecision:
    approved: bool
    reason: str
    risk: PositionRisk | None = None


class PerpetualRiskEngine:
    def __init__(self, schedule: MaintenanceSchedule, minimum_liquidation_buffer_pct: Decimal = Decimal("0.02")) -> None:
        if minimum_liquidation_buffer_pct < ZERO:
            raise ValueError("Liquidation buffer cannot be negative")
        self.schedule = schedule
        self.minimum_liquidation_buffer_pct = minimum_liquidation_buffer_pct

    def validate_new_position(
        self,
        *,
        side: Side,
        quantity: Decimal,
        entry_price: Decimal,
        stop_price: Decimal,
        leverage: int,
    ) -> EntryMarginDecision:
        if quantity <= ZERO or entry_price <= ZERO or leverage < 1:
            return EntryMarginDecision(False, "Invalid quantity, entry price, or leverage")
        notional = quantity * entry_price
        try:
            bracket = self.schedule.bracket_for(notional)
        except ValueError as exc:
            return EntryMarginDecision(False, str(exc))
        if leverage > bracket.max_leverage:
            return EntryMarginDecision(False, f"Leverage {leverage} exceeds bracket maximum {bracket.max_leverage}")

        initial_margin = notional / Decimal(leverage)
        risk = evaluate_isolated_position(
            symbol=self.schedule.symbol,
            side=side,
            quantity=quantity,
            entry_price=entry_price,
            mark_price=entry_price,
            isolated_wallet=initial_margin,
            schedule=self.schedule,
        )
        if side is Side.LONG:
            buffer = (stop_price - risk.estimated_liquidation_price) / entry_price
            stop_is_safe = stop_price > risk.estimated_liquidation_price
        else:
            buffer = (risk.estimated_liquidation_price - stop_price) / entry_price
            stop_is_safe = stop_price < risk.estimated_liquidation_price
        if not stop_is_safe or buffer < self.minimum_liquidation_buffer_pct:
            return EntryMarginDecision(False, "Estimated liquidation price is too close to or beyond the stop", risk)
        return EntryMarginDecision(True, "Maintenance bracket and liquidation buffer approved", risk)


def cross_margin_health(
    *,
    margin_balance: Decimal,
    positions: Iterable[tuple[Decimal, MaintenanceSchedule]],
) -> tuple[Decimal, Decimal]:
    """Return (aggregate maintenance margin, maintenance/margin-balance ratio)."""
    maintenance = ZERO
    for notional, schedule in positions:
        maintenance += schedule.maintenance_margin(abs(notional))
    ratio = maintenance / margin_balance if margin_balance > ZERO else Decimal("Infinity")
    return maintenance, ratio
