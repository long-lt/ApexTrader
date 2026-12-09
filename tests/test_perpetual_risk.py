from decimal import Decimal

import pytest

from app.models import Side
from app.perpetual_risk import (
    MaintenanceBracket,
    MaintenanceSchedule,
    PerpetualRiskEngine,
    evaluate_isolated_position,
)


def schedule():
    return MaintenanceSchedule(
        "BTCUSDT",
        (
            MaintenanceBracket(
                Decimal("0"), Decimal("50000"), Decimal("0.01"), Decimal("0"), 20
            ),
            MaintenanceBracket(
                Decimal("50000"), Decimal("200000"), Decimal("0.025"), Decimal("750"), 10
            ),
        ),
    )


def test_maintenance_bracket_rejects_negative_maintenance_inside_tier():
    with pytest.raises(ValueError, match="cumulative maintenance"):
        MaintenanceBracket(
            Decimal("0"), Decimal("50000"), Decimal("0.01"), Decimal("1"), 20
        )


def test_maintenance_bracket_changes_with_notional():
    assert schedule().bracket_for(Decimal("10000")).max_leverage == 20
    assert schedule().bracket_for(Decimal("75000")).maintenance_margin(Decimal("75000")) == Decimal("1125.000")


def test_isolated_liquidation_estimate_is_on_correct_side_for_long_and_short():
    long_risk = evaluate_isolated_position(
        symbol="BTCUSDT", side=Side.LONG, quantity=Decimal("1"),
        entry_price=Decimal("100"), mark_price=Decimal("100"),
        isolated_wallet=Decimal("10"), schedule=schedule(),
    )
    short_risk = evaluate_isolated_position(
        symbol="BTCUSDT", side=Side.SHORT, quantity=Decimal("1"),
        entry_price=Decimal("100"), mark_price=Decimal("100"),
        isolated_wallet=Decimal("10"), schedule=schedule(),
    )
    across = evaluate_isolated_position(
        symbol="BTCUSDT", side=Side.SHORT, quantity=Decimal("1"),
        entry_price=Decimal("49000"), mark_price=Decimal("49000"),
        isolated_wallet=Decimal("1979.75"), schedule=schedule(),
    )
    assert across.estimated_liquidation_price.quantize(Decimal("0.01")) == Decimal("50468.05")
    assert long_risk.estimated_liquidation_price < Decimal("100")
    assert short_risk.estimated_liquidation_price > Decimal("100")
    assert long_risk.liquidation_distance_pct > 0
    assert short_risk.liquidation_distance_pct > 0


def test_new_position_rejects_leverage_above_notional_bracket():
    decision = PerpetualRiskEngine(schedule()).validate_new_position(
        side=Side.LONG, quantity=Decimal("600"), entry_price=Decimal("100"),
        stop_price=Decimal("95"), leverage=20,
    )
    assert not decision.approved
    assert "exceeds bracket maximum" in decision.reason


def test_new_position_requires_liquidation_beyond_protective_stop():
    decision = PerpetualRiskEngine(schedule()).validate_new_position(
        side=Side.LONG, quantity=Decimal("1"), entry_price=Decimal("100"),
        stop_price=Decimal("51"), leverage=2,
    )
    assert not decision.approved
    assert "liquidation" in decision.reason.lower()


def test_fully_collateralized_long_and_discontinuous_schedule():
    risk = PerpetualRiskEngine(schedule()).validate_new_position(
        side=Side.LONG, quantity=Decimal(1), entry_price=Decimal(100),
        stop_price=Decimal(90), leverage=1,
    )
    assert risk.approved and risk.risk.estimated_liquidation_price == 0
    from dataclasses import replace
    first, second = schedule().brackets
    with pytest.raises(ValueError, match="Discontinuous"):
        MaintenanceSchedule("BTCUSDT", (first, replace(second, cumulative=Decimal(749))))
