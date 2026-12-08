from __future__ import annotations

from decimal import Decimal
from typing import Any


ZERO = Decimal("0")
DEFAULT_MAX_MARK_AGE_MS = 90_000


def build_derivatives_snapshot(
    symbol: str,
    premium_index: dict[str, Any],
    open_interest: dict[str, Any] | None,
    open_interest_history: list[dict[str, Any]] | None = None,
    *,
    observed_at_ms: int,
    max_mark_age_ms: int = DEFAULT_MAX_MARK_AGE_MS,
) -> dict[str, Any]:
    """Normalize analytics while requiring a fresh source timestamp for mark price."""
    if str(premium_index.get("symbol", symbol)) != symbol:
        raise ValueError("Premium-index symbol does not match requested symbol")
    if open_interest is not None and str(open_interest.get("symbol", symbol)) != symbol:
        raise ValueError("Open-interest symbol does not match requested symbol")

    mark = Decimal(str(premium_index["markPrice"]))
    index = Decimal(str(premium_index["indexPrice"]))
    funding_rate = Decimal(str(premium_index["lastFundingRate"]))
    if mark <= ZERO or index <= ZERO:
        raise ValueError("Binance returned non-positive mark/index price")

    source_time = premium_index.get("time")
    if source_time is None:
        raise ValueError("Premium-index response omitted source timestamp")
    source_time_ms = int(source_time)
    age_ms = int(observed_at_ms) - source_time_ms
    if age_ms < -5_000 or age_ms > max_mark_age_ms:
        raise ValueError(f"Premium-index mark data is stale or timestamp invalid (age_ms={age_ms})")

    interest: Decimal | None = None
    if open_interest is not None:
        interest = Decimal(str(open_interest["openInterest"]))
        if interest < ZERO:
            raise ValueError("Binance returned negative open interest")

    history_rows = sorted(
        open_interest_history or [],
        key=lambda row: int(row.get("timestamp", 0)),
    )
    normalized_history = [
        {
            "timestamp_ms": int(row["timestamp"]),
            "open_interest": str(Decimal(str(row["sumOpenInterest"]))),
            "notional_usdt": str(Decimal(str(row.get("sumOpenInterestValue", "0")))),
        }
        for row in history_rows
    ]
    oi_change_pct: Decimal | None = None
    if len(history_rows) >= 2:
        first = Decimal(str(history_rows[0]["sumOpenInterest"]))
        last = Decimal(str(history_rows[-1]["sumOpenInterest"]))
        if first > ZERO:
            oi_change_pct = (last - first) / first * Decimal("100")

    open_interest_value: Decimal | None = None
    if interest is not None:
        open_interest_value = Decimal(str(open_interest.get("openInterestValue", "0")))
        if open_interest_value <= ZERO:
            open_interest_value = interest * mark

    return {
        "symbol": symbol,
        "observed_at_ms": int(observed_at_ms),
        "source_time_ms": source_time_ms,
        "mark_price": str(mark),
        "index_price": str(index),
        "basis_pct": str((mark - index) / index * Decimal("100")),
        "last_funding_rate": str(funding_rate),
        "next_funding_time_ms": int(premium_index.get("nextFundingTime", 0)),
        "open_interest": str(interest) if interest is not None else None,
        "open_interest_notional_usdt": str(open_interest_value) if open_interest_value is not None else None,
        "open_interest_change_pct": str(oi_change_pct) if oi_change_pct is not None else None,
        "open_interest_history": normalized_history,
        "open_interest_history_available": bool(normalized_history),
        "data_source": "Binance USD-M public market data",
    }
