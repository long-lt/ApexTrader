from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Callable, Generic, Sequence, TypeVar


T = TypeVar("T")
ModelT = TypeVar("ModelT")
ResultT = TypeVar("ResultT")


@dataclass(frozen=True, slots=True)
class WalkForwardFold(Generic[T]):
    fold: int
    train_start: int
    train_end: int
    test_start: int
    test_end: int
    train: tuple[T, ...]
    test: tuple[T, ...]


@dataclass(frozen=True, slots=True)
class WalkForwardResult(Generic[ResultT]):
    fold: int
    test_start: int
    test_end: int
    result: ResultT


def walk_forward_splits(
    rows: Sequence[T],
    *,
    train_size: int,
    test_size: int,
    step_size: int | None = None,
) -> tuple[WalkForwardFold[T], ...]:
    return tuple(_iter_folds(rows, train_size=train_size, test_size=test_size, step_size=step_size))


def _iter_folds(
    rows: Sequence[T],
    *,
    train_size: int,
    test_size: int,
    step_size: int | None = None,
) -> Iterator[WalkForwardFold[T]]:
    """Create strictly chronological, non-overlapping train/test folds."""
    step = test_size if step_size is None else step_size
    if train_size < 2 or test_size < 1 or step < 1:
        raise ValueError("train_size must be >= 2; test_size and step_size must be positive")
    test_start = train_size
    fold = 1
    while test_start + test_size <= len(rows):
        yield WalkForwardFold(
            fold=fold,
            train_start=test_start - train_size,
            train_end=test_start,
            test_start=test_start,
            test_end=test_start + test_size,
            train=tuple(rows[test_start - train_size:test_start]),
            test=tuple(rows[test_start:test_start + test_size]),
        )
        fold += 1
        test_start += step


def run_walk_forward(
    rows: Sequence[T],
    *,
    train_size: int,
    test_size: int,
    fit: Callable[[Sequence[T]], ModelT],
    evaluate: Callable[[ModelT, Sequence[T]], ResultT],
    step_size: int | None = None,
) -> tuple[WalkForwardResult[ResultT], ...]:
    """Fit only on each train window and evaluate on its later, unseen test window."""
    folds = _iter_folds(rows, train_size=train_size, test_size=test_size, step_size=step_size)
    results: list[WalkForwardResult[ResultT]] = []
    for fold in folds:
        model = fit(fold.train)
        result = evaluate(model, fold.test)
        results.append(WalkForwardResult(fold.fold, fold.test_start, fold.test_end, result))
    return tuple(results)
