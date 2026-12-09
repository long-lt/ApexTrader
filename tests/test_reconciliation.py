from app.reconciliation import reconcile_positions
import pytest


def test_position_reconciliation_accepts_matching_one_way_positions():
    local = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01"}]
    broker = [{"symbol": "BTCUSDT", "positionAmt": "0.01"}]
    assert reconcile_positions(local, broker).consistent


def test_position_reconciliation_detects_untracked_and_mismatched_positions():
    local = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01"}]
    broker = [
        {"symbol": "BTCUSDT", "positionAmt": "-0.02"},
        {"symbol": "ETHUSDT", "positionAmt": "0.1"},
        {"symbol": "SOLUSDT", "positionAmt": "0"},
    ]
    result = reconcile_positions(local, broker)
    assert result.broker_only == ("ETHUSDT",)
    assert result.local_only == ()
    assert result.mismatched == ("BTCUSDT",)
    assert not result.consistent


def test_position_reconciliation_fails_closed_when_position_amount_is_missing():
    with pytest.raises(ValueError, match="omitted positionAmt"):
        reconcile_positions([], [{"symbol": "BTCUSDT"}])


def test_duplicate_nonzero_broker_rows_are_ambiguous():
    local = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": "1"}]
    row = {"symbol": "BTCUSDT", "positionAmt": "1"}
    assert not reconcile_positions(local, [row, row]).consistent
    assert reconcile_positions(local, [dict(row, positionAmt="0"), row]).consistent
