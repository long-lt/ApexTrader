import pytest

from app.order_lifecycle import OrderLifecycle, OrderState


def test_unknown_order_can_be_resolved_by_query_without_resubmission():
    lifecycle = OrderLifecycle()
    lifecycle.transition(OrderState.SUBMITTING)
    lifecycle.transition(OrderState.UNKNOWN)
    lifecycle.transition(OrderState.PARTIALLY_FILLED)
    lifecycle.transition(OrderState.CANCELED)
    assert lifecycle.state is OrderState.CANCELED


def test_expired_in_match_is_mapped_to_terminal_cancelled_state():
    lifecycle = OrderLifecycle.from_exchange_status("EXPIRED_IN_MATCH")
    assert lifecycle.state is OrderState.CANCELED


def test_terminal_order_state_cannot_be_reopened():
    lifecycle = OrderLifecycle()
    lifecycle.transition(OrderState.SUBMITTING)
    lifecycle.transition(OrderState.FILLED)
    with pytest.raises(ValueError, match="Invalid order transition"):
        lifecycle.transition(OrderState.NEW)
