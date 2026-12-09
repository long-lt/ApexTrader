from decimal import Decimal

from app.models import Side, SymbolFilters, TradingSignal
from app.risk import RiskManager, floor_to_step


def signal():
    return TradingSignal("abc", "BTCUSDT", Side.LONG, "15m", 1, Decimal("100"), Decimal("1"), Decimal("98"), Decimal("104"), "test")


def filters():
    return SymbolFilters(Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("5"))


def test_quantity_is_floored_to_exchange_step():
    assert floor_to_step(Decimal("1.2349"), Decimal("0.001")) == Decimal("1.234")


def test_risk_manager_approves_within_limits():
    decision = RiskManager().approve(
        signal(), equity=Decimal("10000"), available_balance=Decimal("10000"), leverage=2, daily_pnl=Decimal("0"), weekly_pnl=Decimal("0"),
        high_water_equity=Decimal("10000"), open_positions=0, current_total_notional=Decimal("0"),
        current_total_risk=Decimal("0"), symbol_has_position=False, filters=filters(),
    )
    assert decision.approved
    assert decision.quantity == Decimal("11.904")
    assert decision.risk_amount == Decimal("24.9984")


def test_daily_loss_lock_rejects_new_trades():
    decision = RiskManager().approve(
        signal(), equity=Decimal("10000"), available_balance=Decimal("10000"), leverage=2, daily_pnl=Decimal("-150"), weekly_pnl=Decimal("0"),
        high_water_equity=Decimal("10000"), open_positions=0, current_total_notional=Decimal("0"),
        current_total_risk=Decimal("0"), symbol_has_position=False, filters=filters(),
    )
    assert not decision.approved
    assert "Daily loss" in decision.reason


def test_symbol_position_and_position_count_limits():
    kwargs = dict(equity=Decimal("10000"), available_balance=Decimal("10000"), leverage=2, daily_pnl=Decimal("0"), weekly_pnl=Decimal("0"),
                  high_water_equity=Decimal("10000"), current_total_notional=Decimal("0"),
                  current_total_risk=Decimal("0"), filters=filters())
    rm = RiskManager()
    assert not rm.approve(signal(), open_positions=2, symbol_has_position=False, **kwargs).approved
    assert not rm.approve(signal(), open_positions=0, symbol_has_position=True, **kwargs).approved


def test_max_quantity_filter_caps_position_size():
    limited = SymbolFilters(
        Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("5"), Decimal("2")
    )
    decision = RiskManager().approve(
        signal(), equity=Decimal("10000"), available_balance=Decimal("10000"), leverage=2,
        daily_pnl=Decimal("0"), weekly_pnl=Decimal("0"), high_water_equity=Decimal("10000"),
        open_positions=0, current_total_notional=Decimal("0"), current_total_risk=Decimal("0"),
        symbol_has_position=False, filters=limited,
    )
    assert decision.approved
    assert decision.quantity == Decimal("2")


def test_insufficient_initial_margin_is_rejected():
    decision = RiskManager().approve(
        signal(), equity=Decimal("10000"), available_balance=Decimal("100"), leverage=2,
        daily_pnl=Decimal("0"), weekly_pnl=Decimal("0"), high_water_equity=Decimal("10000"),
        open_positions=0, current_total_notional=Decimal("0"), current_total_risk=Decimal("0"),
        symbol_has_position=False, filters=filters(),
    )
    assert not decision.approved
    assert "margin" in decision.reason.lower()
