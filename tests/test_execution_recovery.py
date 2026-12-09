from decimal import Decimal

import pytest

from app.binance import BinanceAPIError
from app.execution import ExecutionService
from app.storage import Store


class FakeSettings:
    orders_allowed = True


class FakeClient:
    settings = FakeSettings()

    def __init__(self):
        self.order = {"status": "FILLED", "executedQty": "0.01", "orderId": 123}
        self.amount = Decimal("0.01")
        self.close_calls = 0

    async def get_order_by_client_id(self, symbol, client_id):
        if client_id.startswith("apxr_"):
            raise BinanceAPIError("Binance HTTP 400: {'code': -2013, 'msg': 'Order does not exist'}")
        return dict(self.order)

    async def user_trades_for_order(self, symbol, order_id):
        assert order_id == 123
        return [{"id": 777, "orderId": 123, "side": "BUY", "qty": "0.01",
                 "realizedPnl": "0", "price": "50000", "commission": "0"}]

    async def trades_since(self, symbol, from_id):
        assert from_id == 777
        return await self.user_trades_for_order(symbol, 123)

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
        assert side == "SELL" and quantity == Decimal("0.01")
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


def test_missing_entry_rolls_back_position(tmp_path):
    path = str(tmp_path / "bot.sqlite3")
    store = Store(path)
    with pytest.raises(KeyError):
        store.save_position(
            symbol="BTCUSDT", side="LONG", quantity=Decimal("0.01"),
            entry_price=Decimal("50000"), stop_price=Decimal("49000"),
            take_profit_price=Decimal("52000"), stop_client_id="apxs_12345678901234567890",
            take_client_id="apxt_12345678901234567890", stop_algo_id=1, take_algo_id=2,
            state="PROTECTED", payload={}, entry_client_order_id="apx_protected",
        )
    assert Store(path).get_position("BTCUSDT") is None


@pytest.mark.parametrize("stage", ["SUBMITTING", "CANCEL_REQUESTED"])
async def test_recovered_open_remainder_is_canceled_and_queried(tmp_path, stage):
    class Client(FakeClient):
        cancels = 0

        async def cancel_order(self, symbol, client_id):
            assert client_id == "apx_cancel"
            self.cancels += 1
            self.order.update(status="CANCELED", executedQty="0")

    store = Store(str(tmp_path / "state.db"))
    store.upsert_order(client_order_id="apx_cancel", symbol="BTCUSDT", signal_id="cancel",
                       order_type="MARKET", side="BUY", quantity=Decimal(".01"),
                       executed_qty=Decimal(0), average_price=Decimal(0), status="SUBMITTING",
                       payload={"_recovery": {"stage": stage}})
    client = Client()
    client.amount = Decimal(0)
    client.order.update(status="NEW", executedQty="0")
    assert await ExecutionService(client, store)._recover_pending_entries()
    assert client.cancels == 1 and not store.pending_entry_orders()


async def test_reopened_equal_size_position_is_not_closed(tmp_path):
    class Reopened(FakeClient):
        async def trades_since(self, symbol, from_id):
            fills = await super().trades_since(symbol, from_id)
            return fills + [dict(fills[0], id=778, orderId=124)]

    store = Store(str(tmp_path / "state.db"))
    store.upsert_order(client_order_id="apx_old", symbol="BTCUSDT", signal_id="old",
                       order_type="MARKET", side="BUY", quantity=Decimal(".01"),
                       executed_qty=Decimal(".01"), average_price=Decimal("50000"), status="FILLED",
                       payload={"_recovery": {"stage": "PROTECTION_PENDING"}})
    client = Reopened()
    assert not await ExecutionService(client, store)._recover_pending_entries()
    assert client.close_calls == 0
    assert store.get_state("trading_state") == "HALTED"


class LiveEntryClient(FakeClient):
    """A local exchange model: the stop survives a failed TP until flat."""
    leverage = 2
    max_spread_bps = 8
    orders_allowed = True

    def __init__(self, mode):
        super().__init__()
        self.settings = self
        self.mode = mode
        self.amount = Decimal(0)
        self.active = {}
        self.entries = 0
        self.order.update(avgPrice="0", cumQuote="500")

    async def exchange_info(self):
        return {"symbols": [{"symbol": "BTCUSDT", "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "1"},
            {"filterType": "LOT_SIZE", "stepSize": ".001", "minQty": ".001"}]}]}

    async def prepare_symbol(self, symbol, leverage):
        pass

    async def book_ticker(self, symbol):
        import time
        return {"bidPrice": "50000", "askPrice": "51000" if self.mode == "wide" else "50001",
                "time": int(time.time() * 1000)}

    async def place_market_order(self, symbol, side, quantity, client_id, *, reduce_only=False):
        if reduce_only:
            if self.mode == "tp_failure":
                assert "apxs_live" in self.active
            return await super().place_market_order(symbol, side, quantity, client_id, reduce_only=True)
        self.entries += 1
        self.amount = quantity
        return self.order.copy()

    async def place_close_position_algo(self, symbol, side, kind, price, client_id):
        if kind == "TAKE_PROFIT_MARKET" and self.mode == "tp_failure":
            raise BinanceAPIError("TP rejected")
        row = {"clientAlgoId": client_id, "algoId": client_id, "algoStatus": "NEW"}
        self.active[client_id] = row
        return row

    async def open_algo_orders(self, symbol):
        return list(self.active.values())

    async def get_algo_order(self, *, algo_id=None, client_algo_id=None):
        if algo_id:
            return {"algoStatus": "CANCELED"}
        return await super().get_algo_order(client_algo_id=client_algo_id)

    async def cancel_algo_order(self, symbol, algo_id):
        assert self.amount == 0
        self.active.pop(algo_id)


@pytest.mark.parametrize("mode", ["wide", "ok", "tp_failure", "storage_failure"])
async def test_submission_to_protection(tmp_path, mode, monkeypatch):
    import sqlite3
    import time
    from app.models import RiskDecision, Side, TradingSignal

    store = Store(str(tmp_path / "state.db"))
    client = LiveEntryClient(mode)
    service = ExecutionService(client, store)
    signal = TradingSignal("live", "BTCUSDT", Side.LONG, "15m", 0, Decimal(50000),
                           Decimal(1), Decimal(49000), Decimal(52000), "", int(time.time()*1000))
    decision = RiskDecision(True, "", Decimal(".01"), Decimal(11))
    if mode == "storage_failure":
        original = store.upsert_order
        def write(**fields):
            if fields["status"] == "FILLED":
                raise sqlite3.OperationalError("unavailable")
            return original(**fields)
        monkeypatch.setattr(store, "upsert_order", write)
    if mode in {"tp_failure", "storage_failure"}:
        with pytest.raises((BinanceAPIError, sqlite3.OperationalError)):
            await service.execute(signal, decision)
        assert client.close_calls == 1 and client.amount == 0 and not client.active
        assert service.storage_failed == (mode == "storage_failure")
    else:
        result = await service.execute(signal, decision)
        if mode == "wide":
            assert client.entries == 0 and result["status"] == "REJECTED"
        else:
            assert len(client.active) == 2 and client.entries == 1 and client.close_calls == 0
            assert Decimal(store.get_order("apx_live")["average_price"]) == 50000
            assert Decimal(store.get_position("BTCUSDT")["entry_price"]) == 50000


async def test_shutdown_drains_filled_entry_before_releasing_client(tmp_path):
    import asyncio
    import time
    from app.engine import TradingEngine
    from app.config import Settings
    from app.models import RiskDecision, Side, TradingSignal

    stop_started, resume = asyncio.Event(), asyncio.Event()

    class SlowStop(LiveEntryClient):
        async def place_close_position_algo(self, symbol, side, kind, price, client_id):
            if kind == "STOP_MARKET":
                stop_started.set()
                await resume.wait()
            return await super().place_close_position_algo(symbol, side, kind, price, client_id)

    client = SlowStop("ok")
    store = Store(str(tmp_path / "state.db"))
    engine = TradingEngine(Settings(_env_file=None), client, store)
    signal = TradingSignal("live", "BTCUSDT", Side.LONG, "15m", 0, Decimal(50000),
                           Decimal(1), Decimal(49000), Decimal(52000), "", int(time.time()*1000))

    async def enter():
        async with engine.entry_lock:
            await engine.execution.execute(signal, RiskDecision(True, "", Decimal(".01"), Decimal(11)))

    entry = asyncio.create_task(enter())
    await asyncio.wait_for(stop_started.wait(), 2)
    shutdown = asyncio.create_task(engine.request_stop())
    await engine.stop_event.wait()
    assert not shutdown.done() and client.amount != 0 and not client.active
    resume.set()
    await asyncio.wait_for(asyncio.gather(entry, shutdown), 2)
    assert store.get_position("BTCUSDT")["state"] == "PROTECTED" and len(client.active) == 2


async def test_flat_fill_ledger_retries_missing_fee_without_closing(tmp_path):
    store = Store(str(tmp_path / "state.db"))
    store.upsert_order(client_order_id="apx_done", symbol="BTCUSDT", signal_id="done",
                       order_type="MARKET", side="BUY", quantity=Decimal(".01"),
                       executed_qty=Decimal(".01"), average_price=Decimal(50000), status="FILLED",
                       payload={"_recovery": {"stage": "FILL_LEDGER_PENDING"}})

    class MissingFee(FakeClient):
        complete = False

        async def user_trades_for_order(self, symbol, order_id):
            base, = await super().user_trades_for_order(symbol, order_id)
            first = dict(base, qty=".005")
            second = dict(first, id=778)
            if not self.complete:
                del second["commission"]
            return [first, second]

    client = MissingFee()
    client.amount = Decimal(0)
    service = ExecutionService(client, store)
    assert not await service._recover_pending_entries()
    assert store.fill_quantity_for_order("apx_done") == Decimal(".005")
    assert store.pending_entry_orders()[0]["payload"]["_recovery"]["stage"] == "FILL_LEDGER_PENDING"
    client.complete = True
    assert await service._recover_pending_entries()
    assert store.fill_quantity_for_order("apx_done") == Decimal(".01")
    assert client.close_calls == 0


@pytest.mark.parametrize("final_qty", [None, "0", ".005"])
async def test_final_quantity_after_partial_cancel(tmp_path, final_qty):
    class Partial(LiveEntryClient):
        async def place_market_order(self, symbol, side, quantity, client_id, *, reduce_only=False):
            assert not reduce_only
            self.amount = Decimal(".005")
            return dict(self.order, executedQty=".005", status="PARTIALLY_FILLED")

        async def cancel_order(self, symbol, client_id):
            self.order.update(status="CANCELED", cumQuote="250")
            if final_qty is None:
                self.order.pop("executedQty")
            else:
                self.order["executedQty"] = final_qty

        async def user_trades_for_order(self, symbol, order_id):
            fill, = await super().user_trades_for_order(symbol, order_id)
            return [dict(fill, qty=".005")]

    import time
    from app.models import RiskDecision, Side, TradingSignal
    store = Store(str(tmp_path / "state.db"))
    client = Partial("ok")
    service = ExecutionService(client, store)
    signal = TradingSignal("live", "BTCUSDT", Side.LONG, "15m", 0, Decimal(50000),
                           Decimal(1), Decimal(49000), Decimal(52000), "", int(time.time()*1000))
    decision = RiskDecision(True, "", Decimal(".01"), Decimal(11))
    if final_qty == ".005":
        await service.execute(signal, decision)
        assert Decimal(store.get_position("BTCUSDT")["quantity"]) == Decimal(".005")
        assert len(client.active) == 2
    else:
        with pytest.raises((ValueError, KeyError)):
            await service.execute(signal, decision)
        assert store.get_state("trading_state") == "HALTED"
        assert not await service._recover_pending_entries()
        assert store.pending_entry_orders()
        assert not client.active and client.close_calls == 0
