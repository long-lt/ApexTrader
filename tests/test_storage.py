from decimal import Decimal

import pytest

from app.storage import Store


def test_signal_reservation_is_idempotent(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    assert store.reserve_signal("signal-1", "BTCUSDT") is True
    assert store.reserve_signal("signal-1", "BTCUSDT") is False


def test_position_ledger_survives_store_reopen_and_calculates_stop_risk(tmp_path):
    path = str(tmp_path / "bot.sqlite3")
    store = Store(path)
    store.save_position(
        symbol="BTCUSDT", side="LONG", quantity=Decimal("0.2"),
        entry_price=Decimal("100"), stop_price=Decimal("95"),
        take_profit_price=Decimal("110"), stop_client_id="stop-1",
        take_client_id="take-1", stop_algo_id=11, take_algo_id=12,
        state="PROTECTED", payload={"signal_id": "sig-1"},
    )
    reopened = Store(path)
    assert reopened.open_positions()[0]["symbol"] == "BTCUSDT"
    assert reopened.total_open_stop_risk() == Decimal("1.0")
    reopened.close_position("BTCUSDT", "test")
    assert reopened.open_positions() == []


def test_pending_entry_orders_and_fill_deduplication_are_durable(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx-pending", symbol="BTCUSDT", signal_id="signal-pending",
        order_type="MARKET", side="BUY", quantity=Decimal("0.01"),
        executed_qty=Decimal("0.01"), average_price=Decimal("50000"),
        status="FILLED", payload={"_signal": {"side": "LONG"}},
    )
    store.set_order_recovery_stage("apx-pending", "PROTECTION_PENDING")
    assert [row["client_order_id"] for row in store.pending_entry_orders()] == ["apx-pending"]

    assert store.add_fill(
        trade_id="trade-1", client_order_id="apx-pending", symbol="BTCUSDT",
        quantity=Decimal("0.01"), price=Decimal("50000"), commission=Decimal("0.1"),
        payload={"id": 1},
    )
    assert not store.add_fill(
        trade_id="trade-1", client_order_id="apx-pending", symbol="BTCUSDT",
        quantity=Decimal("0.01"), price=Decimal("50000"), commission=Decimal("0.1"),
        payload={"id": 1},
    )
    assert store.fill_quantity_for_order("apx-pending") == Decimal("0.01")
    # Decimal values with different textual scales are the same fill.
    assert not store.add_fill(
        trade_id="trade-1", client_order_id="apx-pending", symbol="BTCUSDT",
        quantity=Decimal("0.0100"), price=Decimal("50000.00"), commission=Decimal("0.100"),
        payload={"id": 1},
    )
    with pytest.raises(ValueError, match="Conflicting duplicate fill"):
        store.add_fill(
            trade_id="trade-1", client_order_id="apx-pending", symbol="BTCUSDT",
            quantity=Decimal("0.02"), price=Decimal("50000"), commission=Decimal("0.1"),
            payload={"id": 1},
        )
    store.set_order_recovery_stage("apx-pending", "CANCEL_REQUESTED")
    assert [row["client_order_id"] for row in store.pending_entry_orders()] == ["apx-pending"]

    store.set_order_recovery_stage("apx-pending", "PROTECTED")
    assert store.pending_entry_orders() == []
