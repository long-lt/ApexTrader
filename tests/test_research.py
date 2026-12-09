from decimal import Decimal

from app.models import Candle, Side, TradingSignal
from app.research.backtest import BacktestEngine, FundingPoint
from app.research.validation import run_walk_forward, walk_forward_splits


def candle(open_time, open_price, high, low, close, close_time):
    return Candle(
        open_time, Decimal(str(open_price)), Decimal(str(high)),
        Decimal(str(low)), Decimal(str(close)), Decimal("100"), close_time,
    )


def make_signal(signal_id, close_time, ref=100, stop=95, target=110):
    return TradingSignal(
        signal_id, "BTCUSDT", Side.LONG, "15m", close_time,
        Decimal(str(ref)), Decimal("2"), Decimal(str(stop)), Decimal(str(target)), "test",
    )


def test_backtest_enters_on_next_bar_and_resolves_same_bar_stop_first():
    candles = [
        candle(0, 100, 101, 99, 100, 9),
        candle(10, 100, 111, 94, 100, 19),
    ]
    result = BacktestEngine().run(
        candles, [make_signal("signal-1", 9)], starting_equity=Decimal("10000"),
        funding=[FundingPoint(15, Decimal("0.001"))], strategy_version="baseline-v1",
    )
    assert result.trade_count == 1
    assert result.strategy_version == "baseline-v1"
    assert result.trades[0].entry_time_ms == 10
    assert result.trades[0].exit_reason == "stop_loss"
    assert result.total_fees > 0
    assert result.total_funding < 0
    assert result.ending_equity < result.starting_equity


def test_backtest_stop_gap_uses_bar_open_not_stale_stop_trigger():
    candles = [
        candle(0, 100, 101, 99, 100, 9),
        candle(10, 100, 101, 99, 100, 19),
        candle(20, 90, 94, 88, 91, 29),
    ]
    result = BacktestEngine().run(candles, [make_signal("gap", 9)])
    assert result.trade_count == 1
    assert result.trades[0].exit_reason == "stop_loss_gap"
    assert result.trades[0].exit_price < Decimal("90")


def test_backtest_does_not_replay_signals_that_arrived_while_a_position_was_open():
    candles = [
        candle(0, 100, 101, 99, 100, 9),
        candle(10, 100, 102, 99, 101, 19),
        candle(20, 100, 111, 99, 106, 29),
        candle(30, 100, 102, 99, 101, 39),
    ]
    signals = [make_signal("first", 9), make_signal("stale", 19)]
    result = BacktestEngine().run(candles, signals)
    assert result.trade_count == 1
    assert result.trades[0].signal_id == "first"


def test_walk_forward_windows_are_chronological_and_test_data_is_unseen():
    rows = list(range(12))
    folds = walk_forward_splits(rows, train_size=5, test_size=2)
    assert folds[0].train == (0, 1, 2, 3, 4)
    assert folds[0].test == (5, 6)
    assert folds[1].train == (2, 3, 4, 5, 6)
    assert folds[1].test == (7, 8)


def test_walk_forward_fit_never_receives_test_rows():
    rows = list(range(10))
    seen = []

    def fit(train):
        seen.append(("fit", tuple(train)))
        return max(train)

    def evaluate(model, test):
        seen.append(("test", tuple(test)))
        assert model < min(test)
        return sum(test)

    results = run_walk_forward(rows, train_size=4, test_size=2, fit=fit, evaluate=evaluate)
    assert len(results) == 3
    assert all(kind in {"fit", "test"} for kind, _ in seen)


def test_backtest_does_not_charge_funding_after_a_stop_gap_exit():
    candles = [
        candle(0, 100, 101, 99, 100, 9),
        candle(10, 100, 101, 99, 100, 19),
        candle(20, 90, 94, 88, 91, 29),
    ]
    result = BacktestEngine().run(
        candles,
        [make_signal("gap-funding", 9)],
        funding=[FundingPoint(25, Decimal("0.001"), price=Decimal("90"))],
    )
    assert result.trade_count == 1
    assert result.trades[0].exit_reason == "stop_loss_gap"
    assert result.trades[0].exit_time_ms == 20
    assert result.total_funding == 0


def test_one_x_long_exits_at_gap_open_before_funding_and_rejects_future_mark():
    from dataclasses import replace
    candles = [candle(0, 100, 101, 99, 100, 9), candle(10, 100, 102, 99, 101, 19),
               candle(20, 115, 119, 114, 116, 29)]
    signal = make_signal("gap", 9)
    engine = BacktestEngine()
    result = engine.run(candles, [signal], leverage=1, funding=[FundingPoint(21, Decimal(".01"))])
    assert result.trades[0].exit_time_ms == 20 and result.total_funding == 0
    assert engine.run(candles, [replace(signal, mark_source_time_ms=11)], leverage=1).trade_count == 0
