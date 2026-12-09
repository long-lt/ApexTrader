from __future__ import annotations

import hashlib
import math
from decimal import Decimal

from app.indicators import add_indicators, candle_frame
from app.models import Candle, Side, TradingSignal


class HybridStrategy:
    """1h trend + 15m Donchian breakout + RSI/volume confirmation."""

    def __init__(self, max_stop_distance_pct: Decimal = Decimal("0.025")) -> None:
        self.max_stop_distance_pct = max_stop_distance_pct

    @staticmethod
    def _fresh_contiguous(candles: list[Candle], interval_ms: int, now_ms: int) -> bool:
        if len(candles) < 2:
            return False
        if any(
            candles[i].open_time - candles[i - 1].open_time != interval_ms
            for i in range(1, len(candles))
        ):
            return False
        age_ms = now_ms - (candles[-1].close_time + 1)
        return 0 <= age_ms <= interval_ms * 2

    def evaluate(
        self,
        symbol: str,
        candles_1h: list[Candle],
        candles_15m: list[Candle],
        mark_price: Decimal,
        now_ms: int,
        *,
        mark_source_time_ms: int | None = None,
    ) -> TradingSignal | None:
        # Ignore the still-forming candle; close_time must be strictly before now.
        h1 = [c for c in candles_1h if c.close_time < now_ms]
        m15 = [c for c in candles_15m if c.close_time < now_ms]
        if len(h1) < 205 or len(m15) < 30 or mark_price <= 0:
            return None
        if not self._fresh_contiguous(h1, 3_600_000, now_ms):
            return None
        if not self._fresh_contiguous(m15, 900_000, now_ms):
            return None
        # The trend filter uses only EMA50/EMA200; hourly RSI is not a strategy gate.
        required = ("open", "high", "low", "close", "volume")
        if any(
            not math.isfinite(float(getattr(candle, field)))
            for history in (h1, m15)
            for candle in history
            for field in required
        ):
            return None
        h_all = add_indicators(candle_frame(h1))
        m_all = add_indicators(candle_frame(m15))
        h = h_all.dropna(subset=["ema50", "ema200"])
        m = m_all.dropna()
        if len(h) < 2 or len(m) < 2:
            return None
        if h.index[-1] != h_all.index[-1] or m.index[-1] != m_all.index[-1]:
            return None
        trend, prior_trend = h.iloc[-1], h.iloc[-2]
        entry = m.iloc[-1]
        side: Side | None = None
        if trend.close > trend.ema200 and trend.ema50 > trend.ema200 and trend.ema50 > prior_trend.ema50:
            if entry.close > entry.donchian_high20 and 52 <= entry.rsi14 <= 68 and entry.volume > 1.2 * entry.volume_sma20:
                side = Side.LONG
        elif trend.close < trend.ema200 and trend.ema50 < trend.ema200 and trend.ema50 < prior_trend.ema50:
            if entry.close < entry.donchian_low20 and 32 <= entry.rsi14 <= 48 and entry.volume > 1.2 * entry.volume_sma20:
                side = Side.SHORT
        if side is None:
            return None
        atr = Decimal(str(entry.atr14))
        risk_distance = atr * Decimal("1.5")
        if risk_distance <= 0 or risk_distance / mark_price > self.max_stop_distance_pct:
            return None
        stop = mark_price - risk_distance if side is Side.LONG else mark_price + risk_distance
        target_distance = risk_distance * Decimal("2")
        target = mark_price + target_distance if side is Side.LONG else mark_price - target_distance
        raw_id = f"{symbol}:{side}:{int(entry.close_time)}".encode()
        signal_id = hashlib.sha256(raw_id).hexdigest()[:24]
        reason = (
            f"1h trend confirmed; 15m Donchian-20 breakout; "
            f"RSI={entry.rsi14:.1f}; volume_ratio={entry.volume / entry.volume_sma20:.2f}"
        )
        return TradingSignal(
            signal_id, symbol, side, "15m", int(entry.close_time), mark_price,
            atr, stop, target, reason, mark_source_time_ms,
        )
