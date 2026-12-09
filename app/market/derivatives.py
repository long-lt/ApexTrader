from __future__ import annotations

from decimal import Decimal
from typing import Any


ZERO = Decimal("0")
DEFAULT_MAX_MARK_AGE_MS = 90_000


def _optional_decimal(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result >= ZERO else None
    except (ArithmeticError, TypeError, ValueError):
        return None


def build_derivatives_snapshot(
    symbol: str,
    premium_index: dict[str, Any],
    open_interest: dict[str, Any] | None,
    open_interest_history: list[dict[str, Any]] | None = None,
    *,
    observed_at_ms: int,
    max_mark_age_ms: int = DEFAULT_MAX_MARK_AGE_MS,
) -> dict[str, Any]:
    """Normalize analytics, requiring a fresh premium-index mark for signal use.

    Open interest and its history are optional analytics. Invalid optional data
    is recorded as unavailable and cannot block the Hybrid strategy.
    """
    if str(premium_index.get("symbol", symbol)) != symbol:
        raise ValueError("Premium-index symbol does not match requested symbol")

    mark = Decimal(str(premium_index["markPrice"]))
    index = Decimal(str(premium_index["indexPrice"]))
    try:
        rate = Decimal(str(premium_index.get("lastFundingRate")))
        funding_rate = str(rate) if rate.is_finite() else None
    except ArithmeticError:
        funding_rate = None

    def optional_timestamp(value: Any) -> int | None:
        try:
            result = int(str(value))
            return result if result > 0 else None
        except ValueError:
            return None
    if (
        not mark.is_finite() or not index.is_finite()
        or mark <= ZERO or index <= ZERO
    ):
        raise ValueError("Binance returned non-positive or non-finite mark/index/funding data")

    source_time = premium_index.get("time")
    if source_time is None:
        raise ValueError("Premium-index response omitted source timestamp")
    source_time_ms = int(source_time)
    age_ms = int(observed_at_ms) - source_time_ms
    if age_ms < -5_000 or age_ms > max_mark_age_ms:
        raise ValueError(f"Premium-index mark data is stale or timestamp invalid (age_ms={age_ms})")

    oi_time = optional_timestamp(open_interest.get("time")) if isinstance(open_interest, dict) else None
    interest: Decimal | None = None
    interest_error: str | None = None
    if open_interest is not None:
        if not isinstance(open_interest, dict) or str(open_interest.get("symbol", symbol)) != symbol:
            interest_error = "symbol_mismatch_or_invalid_response"
        else:
            interest = _optional_decimal(open_interest.get("openInterest"))
            if interest is None:
                interest_error = "missing_or_invalid_open_interest"
            elif oi_time is None or not -5000 <= observed_at_ms - oi_time <= max_mark_age_ms:
                interest = None
                interest_error = "missing_or_stale_open_interest_timestamp"

    history_rows: list[dict[str, Any]] = []
    for row in open_interest_history or []:
        try:
            timestamp = int(row["timestamp"])
            amount = Decimal(str(row["sumOpenInterest"]))
            notional = Decimal(str(row.get("sumOpenInterestValue", "0")))
            if (
                not amount.is_finite()
                or not notional.is_finite()
                or amount < ZERO
                or notional < ZERO
            ):
                continue
            history_rows.append({
                "timestamp": timestamp,
                "sumOpenInterest": str(amount),
                "sumOpenInterestValue": str(notional),
            })
        except (ArithmeticError, KeyError, TypeError, ValueError):
            continue
    history_rows.sort(key=lambda row: row["timestamp"])
    normalized_history = [
        {
            "timestamp_ms": row["timestamp"],
            "open_interest": row["sumOpenInterest"],
            "notional_usdt": row["sumOpenInterestValue"],
        }
        for row in history_rows
    ]

    oi_change_pct: Decimal | None = None
    if len(history_rows) >= 2:
        first = Decimal(history_rows[0]["sumOpenInterest"])
        last = Decimal(history_rows[-1]["sumOpenInterest"])
        if first > ZERO:
            oi_change_pct = (last - first) / first * Decimal("100")

    open_interest_value: Decimal | None = None
    if interest is not None:
        open_interest_value = _optional_decimal(open_interest.get("openInterestValue"))
        if open_interest_value is None or open_interest_value == ZERO:
            open_interest_value = interest * mark

    return {
        "symbol": symbol,
        "observed_at_ms": int(observed_at_ms),
        "source_time_ms": source_time_ms,
        "mark_price": str(mark),
        "index_price": str(index),
        "basis_pct": str((mark - index) / index * Decimal("100")),
        "last_funding_rate": funding_rate,
        "next_funding_time_ms": optional_timestamp(premium_index.get("nextFundingTime")),
        "open_interest_source_time_ms": oi_time,
        "open_interest": str(interest) if interest is not None else None,
        "open_interest_notional_usdt": str(open_interest_value) if open_interest_value is not None else None,
        "open_interest_change_pct": str(oi_change_pct) if oi_change_pct is not None else None,
        "open_interest_available": interest is not None,
        "open_interest_error": interest_error,
        "open_interest_history": normalized_history,
        "open_interest_history_available": bool(normalized_history),
        "data_source": "Binance USD-M public market data",
    }
