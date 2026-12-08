from decimal import Decimal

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
