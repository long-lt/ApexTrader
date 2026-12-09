from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class OrderState(StrEnum):
    CREATED = "CREATED"
    SUBMITTING = "SUBMITTING"
    UNKNOWN = "UNKNOWN"
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


_TRANSITIONS: dict[OrderState, set[OrderState]] = {
    OrderState.CREATED: {OrderState.SUBMITTING},
    OrderState.SUBMITTING: {
        OrderState.UNKNOWN, OrderState.NEW, OrderState.PARTIALLY_FILLED,
        OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED,
    },
    OrderState.UNKNOWN: {
        OrderState.UNKNOWN, OrderState.NEW, OrderState.PARTIALLY_FILLED,
        OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED,
    },
    OrderState.NEW: {
        OrderState.UNKNOWN, OrderState.PARTIALLY_FILLED, OrderState.FILLED,
        OrderState.CANCELED, OrderState.REJECTED,
    },
    OrderState.PARTIALLY_FILLED: {
        OrderState.UNKNOWN, OrderState.PARTIALLY_FILLED, OrderState.FILLED,
        OrderState.CANCELED,
    },
    OrderState.FILLED: set(),
    OrderState.CANCELED: set(),
    OrderState.REJECTED: set(),
}


@dataclass(slots=True)
class OrderLifecycle:
    state: OrderState = OrderState.CREATED

    def transition(self, next_state: OrderState) -> OrderState:
        if next_state == self.state:
            return self.state
        if next_state not in _TRANSITIONS[self.state]:
            raise ValueError(f"Invalid order transition: {self.state} -> {next_state}")
        self.state = next_state
        return self.state

    @classmethod
    def from_exchange_status(cls, status: str, *, current: OrderState = OrderState.SUBMITTING) -> "OrderLifecycle":
        normalized = status.upper()
        mapping = {
            "NEW": OrderState.NEW,
            "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED,
            "FILLED": OrderState.FILLED,
            "CANCELED": OrderState.CANCELED,
            "EXPIRED": OrderState.CANCELED,
            "EXPIRED_IN_MATCH": OrderState.CANCELED,
            "REJECTED": OrderState.REJECTED,
        }
        if normalized not in mapping:
            raise ValueError(f"Unknown Binance order status: {status}")
        lifecycle = cls(current)
        lifecycle.transition(mapping[normalized])
        return lifecycle
