from app.reconciliation import reconcile_positions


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
