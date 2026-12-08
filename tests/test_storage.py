from app.storage import Store


def test_signal_reservation_is_idempotent(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    assert store.reserve_signal("signal-1", "BTCUSDT") is True
    assert store.reserve_signal("signal-1", "BTCUSDT") is False
