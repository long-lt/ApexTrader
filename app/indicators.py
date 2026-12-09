from __future__ import annotations

import pandas as pd

from app.models import Candle


def candle_frame(candles: list[Candle]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "open_time": [c.open_time for c in candles],
            "close_time": [c.close_time for c in candles],
            "open": [float(c.open) for c in candles],
            "high": [float(c.high) for c in candles],
            "low": [float(c.low) for c in candles],
            "close": [float(c.close) for c in candles],
            "volume": [float(c.volume) for c in candles],
        }
    )


def add_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result["ema50"] = result["close"].ewm(span=50, adjust=False).mean()
    result["ema200"] = result["close"].ewm(span=200, adjust=False).mean()
    delta = result["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    result["rsi14"] = 100 - (100 / (1 + rs))
    prev_close = result["close"].shift(1)
    true_range = pd.concat(
        [result["high"] - result["low"], (result["high"] - prev_close).abs(), (result["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    result["atr14"] = true_range.ewm(alpha=1 / 14, adjust=False).mean()
    result["volume_sma20"] = result["volume"].rolling(20).mean()
    result["donchian_high20"] = result["high"].rolling(20).max().shift(1)
    result["donchian_low20"] = result["low"].rolling(20).min().shift(1)
    return result
