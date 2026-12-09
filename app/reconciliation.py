from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable


ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    broker_only: tuple[str, ...]
    local_only: tuple[str, ...]
    mismatched: tuple[str, ...]

    @property
    def consistent(self) -> bool:
        return not (self.broker_only or self.local_only or self.mismatched)


def reconcile_positions(
    local_positions: Iterable[dict[str, Any]],
    broker_positions: Iterable[dict[str, Any]],
    *,
    quantity_tolerance: Decimal = Decimal("0.00000001"),
) -> ReconciliationReport:
    """Compare one-way local position records with non-zero exchange positions."""
    local = {str(row["symbol"]): row for row in local_positions}
    broker: dict[str, dict[str, Any]] = {}
    duplicates = set()
    for row in broker_positions:
        if "positionAmt" not in row:
            raise ValueError(
                f"Broker position row for {row.get('symbol', 'unknown')} omitted positionAmt"
            )
        amount = Decimal(str(row["positionAmt"]))
        if amount != ZERO:
            symbol = str(row["symbol"])
            if symbol in broker:
                duplicates.add(symbol)
            broker[symbol] = row
    broker_only = sorted(set(broker) - set(local))
    local_only = sorted(set(local) - set(broker))
    mismatched: list[str] = []

    for symbol in sorted(set(local) & set(broker)):
        expected = local[symbol]
        actual = broker[symbol]
        expected_side = str(expected["side"]).upper()
        actual_amount = Decimal(str(actual.get("positionAmt", "0")))
        actual_side = "LONG" if actual_amount > ZERO else "SHORT"
        expected_qty = abs(Decimal(str(expected.get("quantity", "0"))))
        actual_qty = abs(actual_amount)
        if expected_side != actual_side or abs(expected_qty - actual_qty) > quantity_tolerance:
            mismatched.append(symbol)

    return ReconciliationReport(tuple(broker_only), tuple(local_only), tuple(sorted(duplicates.union(mismatched))))
