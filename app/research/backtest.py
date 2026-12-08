from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Sequence

from app.models import Candle, Side, TradingSignal
from app.perpetual_risk import MaintenanceBracket, MaintenanceSchedule


ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class FundingPoint:
    timestamp_ms: int
    rate: Decimal


@dataclass(frozen=True, slots=True)
class BacktestTrade:
    signal_id: str
    symbol: str
    side: Side
    quantity: Decimal
    entry_time_ms: int
    exit_time_ms: int
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    fees: Decimal
    funding: Decimal
    net_pnl: Decimal
    exit_reason: str


@dataclass(frozen=True, slots=True)
class BacktestResult:
    strategy_version: str
    starting_equity: Decimal
    ending_equity: Decimal
    total_return_pct: Decimal
    trade_count: int
    win_rate: Decimal
    profit_factor: Decimal
    expectancy: Decimal
    max_drawdown_pct: Decimal
    total_fees: Decimal
    total_funding: Decimal
    trades: tuple[BacktestTrade, ...]


@dataclass(slots=True)
class _OpenPosition:
    signal: TradingSignal
    quantity: Decimal
    entry_time_ms: int
    entry_price: Decimal
    stop_price: Decimal
    take_profit_price: Decimal
    liquidation_price: Decimal


class BacktestEngine:
    """Single-position OHLC simulator; entries occur no earlier than the next bar.

    Same-bar stop/target ambiguity is resolved against the strategy (stop first).
    Funding is charged/credited only for funding timestamps inside the holding period.
    Liquidation is an estimate based on the selected maintenance bracket, not an
    exchange-exact simulation of fees, insurance-fund rules, or account liquidation.
    """

    def __init__(
        self,
        *,
        fee_rate: Decimal = Decimal("0.0004"),
        slippage_rate: Decimal = Decimal("0.0002"),
        default_maintenance_rate: Decimal = Decimal("0.005"),
    ) -> None:
        if fee_rate < ZERO or slippage_rate < ZERO or not ZERO <= default_maintenance_rate < ONE:
            raise ValueError("Invalid fee, slippage, or maintenance settings")
        self.fee_rate = fee_rate
        self.slippage_rate = slippage_rate
        self.default_maintenance_rate = default_maintenance_rate

    def run(
        self,
        candles: Sequence[Candle],
        signals: Sequence[TradingSignal],
        *,
        starting_equity: Decimal = Decimal("10000"),
        risk_per_trade: Decimal = Decimal("0.0025"),
        leverage: int = 2,
        funding: Iterable[FundingPoint] = (),
        maintenance_schedule: MaintenanceSchedule | None = None,
        strategy_version: str = "hybrid-v1",
    ) -> BacktestResult:
        if starting_equity <= ZERO or not ZERO < risk_per_trade <= Decimal("0.05") or leverage < 1:
            raise ValueError("Invalid starting equity, risk fraction, or leverage")
        ordered = sorted(candles, key=lambda item: item.open_time)
        if any(ordered[i].open_time >= ordered[i + 1].open_time for i in range(len(ordered) - 1)):
            raise ValueError("Candles must have unique, increasing open times")
        signal_rows = sorted(signals, key=lambda item: (item.candle_close_time, item.signal_id))
        funding_rows = sorted(funding, key=lambda item: item.timestamp_ms)
        if not ordered:
            return self._result(starting_equity, starting_equity, [], strategy_version)

        schedule = maintenance_schedule
        if schedule is None:
            schedule = MaintenanceSchedule(
                symbol=signal_rows[0].symbol if signal_rows else "SIMULATED",
                brackets=(MaintenanceBracket(ZERO, Decimal("1E50"), self.default_maintenance_rate, ZERO, leverage),),
            )
        equity = starting_equity
        peak_equity = equity
        max_drawdown = ZERO
        trades: list[BacktestTrade] = []
        position: _OpenPosition | None = None
        signal_index = 0
        funding_index = 0

        for candle in ordered:
            available_signal: TradingSignal | None = None
            while signal_index < len(signal_rows) and signal_rows[signal_index].candle_close_time < candle.open_time:
                candidate = signal_rows[signal_index]
                signal_index += 1
                # Signals that appeared while a position was open are discarded,
                # rather than being executed later using stale market information.
                if position is None and available_signal is None:
                    available_signal = candidate

            if position is None and available_signal is not None:
                signal = available_signal
                if signal.reference_price > ZERO:
                    distance = abs(signal.reference_price - signal.stop_price)
                    target_distance = abs(signal.take_profit_price - signal.reference_price)
                    if distance > ZERO and target_distance > ZERO:
                        direction = ONE if signal.side is Side.LONG else Decimal("-1")
                        entry = candle.open * (ONE + self.slippage_rate * direction)
                        risk_budget = equity * risk_per_trade
                        quantity = min(risk_budget / distance, equity * Decimal(leverage) / entry)
                        if quantity > ZERO:
                            notional = quantity * entry
                            bracket = schedule.bracket_for(notional)
                            if leverage <= bracket.max_leverage:
                                stop = entry - distance if signal.side is Side.LONG else entry + distance
                                target = entry + target_distance if signal.side is Side.LONG else entry - target_distance
                                isolated_wallet = notional / Decimal(leverage)
                                if signal.side is Side.LONG:
                                    liquidation = (
                                        quantity * entry - isolated_wallet - bracket.cumulative
                                    ) / (quantity * (ONE - bracket.maintenance_rate))
                                    safe_vs_stop = liquidation < stop
                                else:
                                    liquidation = (
                                        isolated_wallet + quantity * entry + bracket.cumulative
                                    ) / (quantity * (ONE + bracket.maintenance_rate))
                                    safe_vs_stop = liquidation > stop
                                if safe_vs_stop:
                                    position = _OpenPosition(
                                        signal, quantity, candle.open_time, entry,
                                        stop, target, max(ZERO, liquidation),
                                    )

            if position is None:
                continue

            exit_price: Decimal | None = None
            reason = ""
            direction = ONE if position.signal.side is Side.LONG else Decimal("-1")
            if position.signal.side is Side.LONG:
                if candle.open <= position.liquidation_price:
                    exit_price, reason = candle.open, "liquidation_gap"
                elif candle.open <= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.open >= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"
                elif candle.low <= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.low <= position.liquidation_price:
                    exit_price, reason = position.liquidation_price, "liquidation"
                elif candle.high >= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"
            else:
                if candle.open >= position.liquidation_price:
                    exit_price, reason = candle.open, "liquidation_gap"
                elif candle.open >= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.open <= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"
                elif candle.high >= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.high >= position.liquidation_price:
                    exit_price, reason = position.liquidation_price, "liquidation"
                elif candle.low <= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"

            if exit_price is None and candle is ordered[-1]:
                exit_price, reason = candle.close, "end_of_data"
            if exit_price is None:
                continue

            adverse_exit = exit_price * (ONE - self.slippage_rate * direction)
            gross = position.quantity * (adverse_exit - position.entry_price) * direction
            entry_fee = position.quantity * position.entry_price * self.fee_rate
            exit_fee = position.quantity * adverse_exit * self.fee_rate
            fees = entry_fee + exit_fee
            funding_cashflow = ZERO
            while funding_index < len(funding_rows) and funding_rows[funding_index].timestamp_ms <= candle.close_time:
                point = funding_rows[funding_index]
                funding_index += 1
                if position.entry_time_ms < point.timestamp_ms <= candle.close_time:
                    funding_cashflow += -direction * position.quantity * candle.close * point.rate
            net = gross - fees + funding_cashflow
            trades.append(
                BacktestTrade(
                    signal_id=position.signal.signal_id,
                    symbol=position.signal.symbol,
                    side=position.signal.side,
                    quantity=position.quantity,
                    entry_time_ms=position.entry_time_ms,
                    exit_time_ms=candle.close_time,
                    entry_price=position.entry_price,
                    exit_price=adverse_exit,
                    gross_pnl=gross,
                    fees=fees,
                    funding=funding_cashflow,
                    net_pnl=net,
                    exit_reason=reason,
                )
            )
            equity += net
            peak_equity = max(peak_equity, equity)
            if peak_equity > ZERO:
                max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity)
            position = None

        return self._result(starting_equity, equity, trades, strategy_version, max_drawdown)

    @staticmethod
    def _result(
        starting_equity: Decimal,
        ending_equity: Decimal,
        trades: Sequence[BacktestTrade],
        strategy_version: str,
        max_drawdown: Decimal = ZERO,
    ) -> BacktestResult:
        winners = [trade.net_pnl for trade in trades if trade.net_pnl > ZERO]
        losers = [trade.net_pnl for trade in trades if trade.net_pnl < ZERO]
        gross_profit = sum(winners, ZERO)
        gross_loss = abs(sum(losers, ZERO))
        count = len(trades)
        return BacktestResult(
            strategy_version=strategy_version,
            starting_equity=starting_equity,
            ending_equity=ending_equity,
            total_return_pct=(ending_equity - starting_equity) / starting_equity,
            trade_count=count,
            win_rate=Decimal(len(winners)) / Decimal(count) if count else ZERO,
            profit_factor=gross_profit / gross_loss if gross_loss else (Decimal("Infinity") if gross_profit else ZERO),
            expectancy=sum((trade.net_pnl for trade in trades), ZERO) / Decimal(count) if count else ZERO,
            max_drawdown_pct=max_drawdown,
            total_fees=sum((trade.fees for trade in trades), ZERO),
            total_funding=sum((trade.funding for trade in trades), ZERO),
            trades=tuple(trades),
        )
