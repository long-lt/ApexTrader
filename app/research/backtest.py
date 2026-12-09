from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from collections.abc import Iterable, Sequence

from app.models import Candle, Side, TradingSignal
from app.perpetual_risk import MaintenanceBracket, MaintenanceSchedule


ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class FundingPoint:
    timestamp_ms: int
    rate: Decimal
    price: Decimal | None = None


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
    funding: Decimal = ZERO


class BacktestEngine:
    """Single-position OHLC simulator with conservative intrabar assumptions.

    Same-candle stop/target ambiguity is resolved stop-first. A stop gap exits
    at the next bar open. Funding uses an event price when supplied; otherwise
    it uses the most recent candle close strictly before the funding timestamp.
    Liquidation prices are estimates, not exchange-exact results.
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
        valid_signal_times = {candle.close_time for candle in ordered}
        if not ordered:
            return self._result(starting_equity, starting_equity, [], strategy_version)

        schedule = maintenance_schedule
        if schedule is None:
            schedule = MaintenanceSchedule(
                symbol=signal_rows[0].symbol if signal_rows else "SIMULATED",
                brackets=(
                    MaintenanceBracket(ZERO, Decimal("1E50"), self.default_maintenance_rate, ZERO, leverage),
                ),
            )
        cash_equity = starting_equity
        peak_equity = starting_equity
        max_drawdown = ZERO
        trades: list[BacktestTrade] = []
        position: _OpenPosition | None = None
        signal_index = 0
        funding_index = 0

        def update_drawdown(marked_equity: Decimal) -> None:
            nonlocal peak_equity, max_drawdown
            peak_equity = max(peak_equity, marked_equity)
            if peak_equity > ZERO:
                max_drawdown = max(max_drawdown, (peak_equity - marked_equity) / peak_equity)

        def funding_event_price(point: FundingPoint, candle_index: int, fallback: Decimal) -> Decimal:
            if point.price is not None:
                if point.price <= ZERO:
                    raise ValueError("Funding event price must be positive")
                return point.price
            # Avoid using the current candle close if funding settles before that close.
            for previous_index in range(candle_index, -1, -1):
                previous = ordered[previous_index]
                if previous.close_time < point.timestamp_ms:
                    return previous.close
            return fallback

        for candle_index, candle in enumerate(ordered):
            available_signal: TradingSignal | None = None
            while (
                signal_index < len(signal_rows)
                and signal_rows[signal_index].candle_close_time < candle.open_time
            ):
                candidate = signal_rows[signal_index]
                signal_index += 1
                # Ignore signals that do not correspond to an actual historical
                # candle. Among eligible candidates, use the newest one.
                if (candidate.candle_close_time in valid_signal_times and position is None
                    and (candidate.mark_source_time_ms is None or candidate.mark_source_time_ms <= candle.open_time)
                ):
                    available_signal = candidate

            if position is None and available_signal is not None and available_signal.reference_price > ZERO:
                signal = available_signal
                distance = abs(signal.reference_price - signal.stop_price)
                target_distance = abs(signal.take_profit_price - signal.reference_price)
                if distance > ZERO and target_distance > ZERO:
                    direction = ONE if signal.side is Side.LONG else Decimal("-1")
                    entry = candle.open * (ONE + self.slippage_rate * direction)
                    risk_budget = cash_equity * risk_per_trade
                    quantity = min(risk_budget / distance, cash_equity / (entry * (ONE / Decimal(leverage) + self.fee_rate)))
                    if quantity > ZERO:
                        notional = quantity * entry
                        try:
                            bracket = schedule.bracket_for(notional)
                        except ValueError:
                            bracket = None
                        if bracket is not None and leverage <= bracket.max_leverage:
                            stop = entry - distance if signal.side is Side.LONG else entry + distance
                            target = (
                                entry + target_distance
                                if signal.side is Side.LONG else entry - target_distance
                            )
                            isolated_wallet = notional / Decimal(leverage)
                            try:
                                liquidation = schedule.liquidation_price(
                                    side=signal.side,
                                    quantity=quantity,
                                    entry_price=entry,
                                    isolated_wallet=isolated_wallet,
                                )
                            except ValueError:
                                liquidation = None
                            if liquidation is not None:
                                safe_vs_stop = (
                                    liquidation < stop
                                    if signal.side is Side.LONG else liquidation > stop
                                )
                                if safe_vs_stop:
                                    position = _OpenPosition(
                                        signal, quantity, candle.open_time, entry,
                                        stop, target, liquidation,
                                    )

            if position is None:
                continue

            direction = ONE if position.signal.side is Side.LONG else Decimal("-1")
            exit_price: Decimal | None = None
            reason = ""
            gap_exit = False
            if position.signal.side is Side.LONG:
                if candle.open <= position.liquidation_price:
                    exit_price, reason, gap_exit = candle.open, "liquidation_gap", True
                elif candle.open <= position.stop_price:
                    exit_price, reason, gap_exit = candle.open, "stop_loss_gap", True
                elif candle.open >= position.take_profit_price:
                    exit_price, reason, gap_exit = position.take_profit_price, "take_profit", True
                elif candle.low <= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.low <= position.liquidation_price:
                    exit_price, reason = position.liquidation_price, "liquidation"
                elif candle.high >= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"
            else:
                if candle.open >= position.liquidation_price:
                    exit_price, reason, gap_exit = candle.open, "liquidation_gap", True
                elif candle.open >= position.stop_price:
                    exit_price, reason, gap_exit = candle.open, "stop_loss_gap", True
                elif candle.open <= position.take_profit_price:
                    exit_price, reason, gap_exit = position.take_profit_price, "take_profit", True
                elif candle.high >= position.stop_price:
                    exit_price, reason = position.stop_price, "stop_loss"
                elif candle.high >= position.liquidation_price:
                    exit_price, reason = position.liquidation_price, "liquidation"
                elif candle.low <= position.take_profit_price:
                    exit_price, reason = position.take_profit_price, "take_profit"

            if exit_price is None and candle_index == len(ordered) - 1:
                exit_price, reason = candle.close, "end_of_data"

            # A gap exit occurs at the bar open; do not include a funding event
            # that occurs later in that same candle.
            exit_time_ms = candle.open_time if gap_exit else candle.close_time
            funding_horizon = exit_time_ms if exit_price is not None else candle.close_time
            while (
                funding_index < len(funding_rows)
                and funding_rows[funding_index].timestamp_ms <= funding_horizon
            ):
                point = funding_rows[funding_index]
                funding_index += 1
                if position.entry_time_ms < point.timestamp_ms <= funding_horizon:
                    event_price = funding_event_price(point, candle_index, position.entry_price)
                    position.funding += -direction * position.quantity * event_price * point.rate

            entry_fee = position.quantity * position.entry_price * self.fee_rate
            if exit_price is None:
                unrealized = position.quantity * (candle.close - position.entry_price) * direction
                # Include open PnL, accrued funding, and entry fees in every
                # candle's equity curve rather than waiting for settlement.
                update_drawdown(cash_equity - entry_fee + unrealized + position.funding)
                continue

            adverse_exit = exit_price * (ONE - self.slippage_rate * direction)
            gross = position.quantity * (adverse_exit - position.entry_price) * direction
            exit_fee = position.quantity * adverse_exit * self.fee_rate
            fees = entry_fee + exit_fee
            net = gross - fees + position.funding
            trades.append(
                BacktestTrade(
                    signal_id=position.signal.signal_id,
                    symbol=position.signal.symbol,
                    side=position.signal.side,
                    quantity=position.quantity,
                    entry_time_ms=position.entry_time_ms,
                    exit_time_ms=exit_time_ms,
                    entry_price=position.entry_price,
                    exit_price=adverse_exit,
                    gross_pnl=gross,
                    fees=fees,
                    funding=position.funding,
                    net_pnl=net,
                    exit_reason=reason,
                )
            )
            cash_equity += net
            update_drawdown(cash_equity)
            position = None

        return self._result(starting_equity, cash_equity, trades, strategy_version, max_drawdown)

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
