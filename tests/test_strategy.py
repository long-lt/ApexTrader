from decimal import Decimal

from app.models import Candle
from app.strategy import HybridStrategy


def make_candles(count: int, interval_ms: int, start: float = 100.0, step: float = 0.1) -> list[Candle]:
    rows = []
    for i in range(count):
        price = start + i * step
        open_time = i * interval_ms
        rows.append(Candle(open_time, Decimal(str(price - 0.02)), Decimal(str(price + 0.2)),
                           Decimal(str(price - 0.2)), Decimal(str(price)), Decimal("1000"),
                           open_time + interval_ms - 1))
    return rows


def test_strategy_waits_for_sufficient_closed_candles():
    strategy = HybridStrategy()
    result = strategy.evaluate("BTCUSDT", make_candles(100, 3_600_000), make_candles(100, 900_000), Decimal("110"), 10**15)
    assert result is None


def test_current_unclosed_candle_is_ignored():
    h1 = make_candles(230, 3_600_000)
    m15 = make_candles(80, 900_000)
    now = m15[-1].close_time
    result = HybridStrategy().evaluate("BTCUSDT", h1, m15, Decimal("120"), now)
    # The latest 15m candle is still forming at the supplied timestamp.
    assert result is None
