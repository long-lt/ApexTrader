from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any


class Store:
    """SQLite event store plus durable order/position recovery ledger."""

    def __init__(self, database_path: str) -> None:
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    symbol TEXT,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS processed_signals (
                    signal_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS orders (
                    client_order_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    executed_qty TEXT NOT NULL DEFAULT '0',
                    average_price TEXT NOT NULL DEFAULT '0',
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS fills (
                    trade_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    commission TEXT NOT NULL DEFAULT '0',
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (symbol, trade_id)
                );
                CREATE TABLE IF NOT EXISTS positions (
                    symbol TEXT PRIMARY KEY,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    entry_price TEXT NOT NULL,
                    stop_price TEXT NOT NULL,
                    take_profit_price TEXT NOT NULL,
                    stop_client_id TEXT NOT NULL,
                    take_client_id TEXT NOT NULL,
                    stop_algo_id TEXT,
                    take_algo_id TEXT,
                    state TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS market_snapshots (
                    symbol TEXT PRIMARY KEY,
                    observed_at_ms INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at);
                CREATE INDEX IF NOT EXISTS idx_orders_symbol_status ON orders(symbol, status);
                CREATE INDEX IF NOT EXISTS idx_positions_state ON positions(state);
                """
            )

    def add_event(self, event_type: str, payload: dict[str, Any], symbol: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events(event_type, symbol, payload) VALUES (?, ?, ?)",
                (event_type, symbol, json.dumps(payload, default=str)),
            )

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def reserve_signal(self, signal_id: str, symbol: str) -> bool:
        """Atomically reserve a candle signal so repeated scans cannot execute it twice."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO processed_signals(signal_id, symbol) VALUES (?, ?)",
                (signal_id, symbol),
            )
            return cursor.rowcount == 1

    def upsert_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        signal_id: str,
        order_type: str,
        side: str,
        quantity: Decimal,
        executed_qty: Decimal,
        average_price: Decimal,
        status: str,
        payload: dict[str, Any],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO orders(
                    client_order_id, symbol, signal_id, order_type, side, quantity,
                    executed_qty, average_price, status, payload, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(client_order_id) DO UPDATE SET
                    executed_qty=excluded.executed_qty,
                    average_price=excluded.average_price,
                    status=excluded.status,
                    payload=excluded.payload,
                    updated_at=datetime('now')
                """,
                (
                    client_order_id, symbol, signal_id, order_type, side, str(quantity),
                    str(executed_qty), str(average_price), status,
                    json.dumps(payload, default=str),
                ),
            )

    def get_order(self, client_order_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
        return dict(row) | {"payload": json.loads(row["payload"])} if row else None

    def set_order_recovery_stage(self, client_order_id: str, stage: str) -> None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM orders WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown order {client_order_id}")
            payload = json.loads(row["payload"])
            payload.setdefault("_recovery", {})["stage"] = stage
            conn.execute(
                "UPDATE orders SET payload=?, updated_at=datetime('now') WHERE client_order_id=?",
                (json.dumps(payload, default=str), client_order_id),
            )

    def pending_entry_orders(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE order_type='MARKET' AND (
                    json_extract(payload, '$._recovery.stage') IN
                       ('SUBMITTING', 'CANCEL_REQUESTED', 'PROTECTION_PENDING',
                        'FILL_LEDGER_PENDING')
                    OR (
                        status IN ('SUBMITTING', 'UNKNOWN', 'NEW', 'PARTIALLY_FILLED')
                        AND COALESCE(json_extract(payload, '$._recovery.stage'), '') NOT IN
                            ('PROTECTED', 'RESOLVED', 'RESOLVED_BY_RECOVERY_CLOSE',
                             'MANUAL_REVIEW_REQUIRED')
                    )
                )
                ORDER BY updated_at, client_order_id
                """
            ).fetchall()
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def release_prepared_entry(self, client_order_id: str) -> None:
        """Allow fresh market and risk checks on an unsubmitted signal."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT signal_id FROM orders WHERE client_order_id=? AND status='SUBMITTING' "
                "AND json_extract(payload, '$._recovery.stage')='PREPARING'",
                (client_order_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Entry is no longer in preparation")
            conn.execute("DELETE FROM orders WHERE client_order_id=?", (client_order_id,))
            conn.execute("DELETE FROM processed_signals WHERE signal_id=?", (row["signal_id"],))

    def tracked_symbols(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT symbol FROM orders UNION SELECT symbol FROM positions"
            ).fetchall()
        return {str(row["symbol"]) for row in rows}

    def fill_quantity_for_order(self, client_order_id: str) -> Decimal:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT quantity FROM fills WHERE client_order_id=?", (client_order_id,)
            ).fetchall()
        return sum((Decimal(str(row["quantity"])) for row in rows), Decimal("0"))

    def add_fill(
        self,
        *,
        trade_id: str,
        client_order_id: str,
        symbol: str,
        quantity: Decimal,
        price: Decimal,
        commission: Decimal,
        payload: dict[str, Any],
    ) -> bool:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT client_order_id, quantity, price, commission FROM fills WHERE symbol=? AND trade_id=?",
                (symbol, trade_id),
            ).fetchone()
            if existing is not None:
                numeric_match = (
                    existing["client_order_id"] == client_order_id
                    and Decimal(str(existing["quantity"])) == quantity
                    and Decimal(str(existing["price"])) == price
                    and Decimal(str(existing["commission"])) == commission
                )
                if not numeric_match:
                    raise ValueError(f"Conflicting duplicate fill {symbol}:{trade_id}")
                return False
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO fills(
                    trade_id, client_order_id, symbol, quantity, price, commission, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_id, client_order_id, symbol, str(quantity), str(price),
                    str(commission), json.dumps(payload, default=str),
                ),
            )
            return cursor.rowcount == 1

    def save_position(
        self,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        entry_price: Decimal,
        stop_price: Decimal,
        take_profit_price: Decimal,
        stop_client_id: str,
        take_client_id: str,
        stop_algo_id: str | int | None,
        take_algo_id: str | int | None,
        state: str,
        payload: dict[str, Any],
        entry_client_order_id: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO positions(
                    symbol, side, quantity, entry_price, stop_price, take_profit_price,
                    stop_client_id, take_client_id, stop_algo_id, take_algo_id,
                    state, payload, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(symbol) DO UPDATE SET
                    side=excluded.side, quantity=excluded.quantity, entry_price=excluded.entry_price,
                    stop_price=excluded.stop_price, take_profit_price=excluded.take_profit_price,
                    stop_client_id=excluded.stop_client_id, take_client_id=excluded.take_client_id,
                    stop_algo_id=excluded.stop_algo_id, take_algo_id=excluded.take_algo_id,
                    state=excluded.state, payload=excluded.payload, updated_at=datetime('now')
                """,
                (
                    symbol, side, str(quantity), str(entry_price), str(stop_price),
                    str(take_profit_price), stop_client_id, take_client_id,
                    str(stop_algo_id) if stop_algo_id is not None else None,
                    str(take_algo_id) if take_algo_id is not None else None,
                    state, json.dumps(payload, default=str),
                ),
            )
            if entry_client_order_id:
                order_row = conn.execute(
                    "SELECT payload FROM orders WHERE client_order_id=?",
                    (entry_client_order_id,),
                ).fetchone()
                if order_row is None:
                    raise KeyError(f"Unknown entry order {entry_client_order_id}")
                order_payload = json.loads(order_row["payload"])
                order_payload.setdefault("_recovery", {})["stage"] = "FILL_LEDGER_PENDING"
                conn.execute(
                    "UPDATE orders SET payload=?, updated_at=datetime('now') WHERE client_order_id=?",
                    (json.dumps(order_payload, default=str), entry_client_order_id),
                )

    def open_positions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE state NOT IN ('CLOSED', 'CANCELED') ORDER BY symbol"
            ).fetchall()
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def get_position(self, symbol: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE symbol=?", (symbol,)).fetchone()
        return dict(row) | {"payload": json.loads(row["payload"])} if row else None

    def set_position_state(self, symbol: str, state: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE positions SET state=?, updated_at=datetime('now') WHERE symbol=?",
                (state, symbol),
            )

    def close_position(self, symbol: str, reason: str) -> None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM positions WHERE symbol=?", (symbol,)).fetchone()
            payload = json.loads(row["payload"]) if row else {}
            payload["close_reason"] = reason
            conn.execute(
                "UPDATE positions SET state='CLOSED', payload=?, updated_at=datetime('now') WHERE symbol=?",
                (json.dumps(payload, default=str), symbol),
            )

    def total_open_stop_risk(self) -> Decimal:
        positions = self.open_positions()
        return sum(
            (
                abs(Decimal(str(row["quantity"])))
                * abs(Decimal(str(row["entry_price"])) - Decimal(str(row["stop_price"])))
                for row in positions
            ),
            Decimal("0"),
        )

    def save_derivatives_snapshot(self, snapshot: dict[str, Any]) -> None:
        symbol = str(snapshot["symbol"])
        observed_at_ms = int(snapshot["observed_at_ms"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO market_snapshots(symbol, observed_at_ms, payload, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(symbol) DO UPDATE SET
                    observed_at_ms=excluded.observed_at_ms,
                    payload=excluded.payload,
                    updated_at=datetime('now')
                """,
                (symbol, observed_at_ms, json.dumps(snapshot, default=str)),
            )

    def latest_derivatives_snapshots(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM market_snapshots ORDER BY symbol"
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO bot_state(key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (key, value),
            )

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_state WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default
