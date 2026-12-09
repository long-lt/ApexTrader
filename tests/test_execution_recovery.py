from decimal import Decimal

from app.binance import BinanceAPIError
from app.execution import ExecutionService
from app.storage import Store


class FakeSettings:
    orders_allowed = True


class FakeClient:
    settings = FakeSettings()

    def __init__(self):
        self.order = {"status": "FILLED", "executedQty": "0.01"}
        self.amount = Decimal("0.01")
        self.close_calls = 0

    async def get_order_by_client_id(self, symbol, client_id):
        if client_id.startswith("apxr_"):
            raise BinanceAPIError("Binance HTTP 400: {'code': -2013, 'msg': 'Order does not exist'}")
        return dict(self.order)

    async def positions(self, symbol=None):
        if self.amount == 0:
            return []
        return [{"symbol": symbol, "positionAmt": str(self.amount)}]

    async def open_orders(self, symbol):
        return []

    async def open_algo_orders(self, symbol):
        return []

    async def get_algo_order(self, *, algo_id=None, client_algo_id=None):
        raise BinanceAPIError("Binance HTTP 400: {'code': -2013, 'msg': 'Order does not exist'}")

    async def place_market_order(self, symbol, side, quantity, client_id, *, reduce_only=False):
        assert reduce_only is True
        self.close_calls += 1
        self.amount = Decimal("0")
        return {"status": "FILLED", "executedQty": str(quantity)}


async def test_protected_position_and_ledger_pending_stage_are_atomic(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx_protected", symbol="BTCUSDT", signal_id="12345678901234567890",
        order_type="MARKET", side="BUY", quantity=Decimal("0.01"),
        executed_qty=Decimal("0.01"), average_price=Decimal("50000"),
        status="SUBMITTING",
        payload={"_recovery": {"stage": "PROTECTION_PENDING"}},
    )
    store.save_position(
        symbol="BTCUSDT", side="LONG", quantity=Decimal("0.01"),
        entry_price=Decimal("50000"), stop_price=Decimal("49000"),
        take_profit_price=Decimal("52000"), stop_client_id="apxs_12345678901234567890",
        take_client_id="apxt_12345678901234567890", stop_algo_id=1, take_algo_id=2,
        state="PROTECTED", payload={}, entry_client_order_id="apx_protected",
    )
    order = store.get_order("apx_protected")
    assert order["payload"]["_recovery"]["stage"] == "FILL_LEDGER_PENDING"
    pending = store.pending_entry_orders()
    assert len(pending) == 1
    assert pending[0]["client_order_id"] == "apx_protected"


class ProtectedRecoveryClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.order = {
            "status": "FILLED", "executedQty": "0.01",
            "avgPrice": "50000", "orderId": 123,
        }
        self.protection_ids = {
            "apxs_12345678901234567890", "apxt_12345678901234567890"
        }

    async def open_algo_orders(self, symbol):
        return [
            {"clientAlgoId": client_id, "algoStatus": "NEW"}
            for client_id in self.protection_ids
        ]

    async def user_trades_for_order(self, symbol, order_id):
        assert order_id == 123
        return [{
            "id": 777, "qty": "0.01", "price": "50000",
            "commission": "0", "symbol": symbol,
        }]


async def test_fill_ledger_pending_recovers_without_closing_protected_position(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx_protected", symbol="BTCUSDT",
        signal_id="12345678901234567890", order_type="MARKET",
        side="BUY", quantity=Decimal("0.01"), executed_qty=Decimal("0.01"),
        average_price=Decimal("50000"), status="FILLED",
        payload={"_recovery": {"stage": "PROTECTION_PENDING"}},
    )
    store.save_position(
        symbol="BTCUSDT", side="LONG", quantity=Decimal("0.01"),
        entry_price=Decimal("50000"), stop_price=Decimal("49000"),
        take_profit_price=Decimal("52000"),
        stop_client_id="apxs_12345678901234567890",
        take_client_id="apxt_12345678901234567890",
        stop_algo_id=1, take_algo_id=2, state="PROTECTED", payload={},
        entry_client_order_id="apx_protected",
    )
    client = ProtectedRecoveryClient()
    service = ExecutionService(client, store)

    assert await service._recover_pending_entries() is True
    assert client.close_calls == 0
    assert client.amount == Decimal("0.01")
    assert store.fill_quantity_for_order("apx_protected") == Decimal("0.01")
    assert store.get_order("apx_protected")["payload"]["_recovery"]["stage"] == "PROTECTED"
    assert store.pending_entry_orders() == []


async def test_recovery_will_not_close_equal_quantity_different_local_position(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx_old", symbol="BTCUSDT",
        signal_id="12345678901234567890", order_type="MARKET",
        side="BUY", quantity=Decimal("0.01"), executed_qty=Decimal("0.01"),
        average_price=Decimal("50000"), status="FILLED",
        payload={"_recovery": {"stage": "PROTECTION_PENDING"}},
    )
    store.save_position(
        symbol="BTCUSDT", side="LONG", quantity=Decimal("0.01"),
        entry_price=Decimal("50100"), stop_price=Decimal("49000"),
        take_profit_price=Decimal("52300"),
        stop_client_id="apxs_a_different_position",
        take_client_id="apxt_a_different_position",
        stop_algo_id=3, take_algo_id=4, state="PROTECTED", payload={},
    )
    client = FakeClient()
    service = ExecutionService(client, store)

    assert await service._recover_pending_entries() is False
    assert client.close_calls == 0
    assert client.amount == Decimal("0.01")
    assert store.get_order("apx_old")["payload"]["_recovery"]["stage"] == "MANUAL_REVIEW_REQUIRED"


async def test_recovery_does_not_close_a_smaller_unrelated_position(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx_later", symbol="BTCUSDT", signal_id="laterposition1234567890",
        order_type="MARKET", side="BUY", quantity=Decimal("0.01"),
        executed_qty=Decimal("0.01"), average_price=Decimal("50000"),
        status="SUBMITTING", payload={"_recovery": {"stage": "PROTECTION_PENDING"}},
    )
    client = FakeClient()
    client.amount = Decimal("0.005")
    service = ExecutionService(client, store)

    assert await service._recover_pending_entries() is False
    assert client.close_calls == 0
    assert client.amount == Decimal("0.005")
    assert store.get_order("apx_later")["payload"]["_recovery"]["stage"] == "MANUAL_REVIEW_REQUIRED"


async def test_restart_recovery_flattens_filled_unprotected_entry_and_marks_resolved(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.upsert_order(
        client_order_id="apx_deadbeef", symbol="BTCUSDT", signal_id="deadbeef1234567890123456",
        order_type="MARKET", side="BUY", quantity=Decimal("0.01"),
        executed_qty=Decimal("0.01"), average_price=Decimal("50000"),
        status="FILLED", payload={"_recovery": {"stage": "PROTECTION_PENDING"}},
    )
    client = FakeClient()
    service = ExecutionService(client, store)

    assert await service._recover_pending_entries() is True
    assert client.close_calls == 1
    assert client.amount == 0
    assert store.pending_entry_orders() == []
    assert store.get_order("apx_deadbeef")["payload"]["_recovery"]["stage"] == "RESOLVED_BY_RECOVERY_CLOSE"
