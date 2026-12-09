from decimal import Decimal

from app.models import Side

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


def make_breakout_market():
    h1 = make_candles(230, 3_600_000, start=100, step=0.1)
    m15 = make_candles(920, 900_000, start=100, step=0.025)
    closes = [Decimal("123") - Decimal("0.25") * index for index in range(20)] + [Decimal("123.2")]
    first = len(m15) - len(closes)
    for offset, close in enumerate(closes):
        index = first + offset
        open_time = index * 900_000
        previous = m15[index - 1].close
        m15[index] = Candle(
            open_time, previous, Decimal(str(close)) + Decimal("0.1"),
            min(previous, Decimal(str(close))) - Decimal("0.1"),
            Decimal(str(close)), Decimal("200") if offset == len(closes) - 1 else Decimal("100"),
            open_time + 900_000 - 1,
        )
    return h1, m15, len(h1) * 3_600_000


def test_strategy_emits_long_signal_only_after_a_fresh_breakout_candle_closes():
    h1, m15, now_ms = make_breakout_market()
    strategy = HybridStrategy()
    assert strategy.evaluate("BTCUSDT", h1, m15, Decimal("123.2"), now_ms - 1) is None
    signal = strategy.evaluate(
        "BTCUSDT", h1, m15, Decimal("123.2"), now_ms,
        mark_source_time_ms=now_ms,
    )
    assert signal is not None
    assert signal.side is Side.LONG
    assert signal.mark_source_time_ms == now_ms


def test_strategy_rejects_stale_or_gapped_market_candles():
    h1, m15, now_ms = make_breakout_market()
    strategy = HybridStrategy()
    assert strategy.evaluate("BTCUSDT", h1, m15, Decimal("123.2"), now_ms) is not None
    assert strategy.evaluate(
        "BTCUSDT", h1, m15, Decimal("123.2"), now_ms + 3 * 900_000
    ) is None
    gapped = m15.copy()
    gapped.pop(-2)
    assert strategy.evaluate("BTCUSDT", h1, gapped, Decimal("123.2"), now_ms) is None


def test_strategy_rejects_non_finite_latest_closed_candle_without_backshifting():
    h1, m15, now_ms = make_breakout_market()
    assert HybridStrategy().evaluate(
        "BTCUSDT", h1, m15, Decimal("123.2"), now_ms
    ) is not None
    invalid = m15.copy()
    last = invalid[-1]
    invalid[-1] = Candle(
        last.open_time, last.open, last.high, last.low, last.close,
        Decimal("NaN"), last.close_time,
    )
    assert HybridStrategy().evaluate(
        "BTCUSDT", h1, invalid, Decimal("123.2"), now_ms
    ) is None


def test_historical_nonfinite_volume_suppresses_otherwise_valid_signal():
    from dataclasses import replace
    h1, m15, now = make_breakout_market()
    for history in (h1, m15):
        original = history[0]
        history[0] = replace(original, volume=Decimal("NaN"))
        assert HybridStrategy().evaluate("BTCUSDT", h1, m15, Decimal("123.2"), now) is None
        history[0] = original
