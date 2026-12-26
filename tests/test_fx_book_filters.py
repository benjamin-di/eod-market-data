"""Synthetic coverage for filtering FX observations before loading the book."""

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from eod_market_data import Batch, MarketDB, Point, ReadStore

DAY = date(2025, 1, 6)


@pytest.mark.parametrize(
    ("pairs", "expected"),
    [
        (None, {"EUR/USD", "EUR/GBP", "JPY/CHF"}),
        ([], set()),
        ([("USD", "GBP")], {"EUR/USD", "EUR/GBP"}),
    ],
)
@pytest.mark.parametrize("start", [None, DAY])
@pytest.mark.parametrize("end", [None, DAY])
def test_fx_book_optional_filters(tmp_path: Path, pairs, expected, start, end) -> None:
    db = MarketDB(tmp_path / "fx.db")
    days = [DAY + timedelta(days=i) for i in (-1, 0, 1)]
    points = [
        Point(sid, d, "seed", "fx_rate", rate)
        for d in days
        for sid, rate in (("EUR/USD", 1.2), ("EUR/GBP", 0.9), ("JPY/CHF", 0.01))
    ]
    points.append(Point("EUR/USD", DAY, "other", "yield_pct", 0.03))
    db.ingest(Batch(source="seed", points=tuple(points)))
    book = ReadStore.open(db.path).fx_book(pairs=pairs, start=start, end=end)
    assert book.series_ids() == expected
    assert book.providers == (["seed"] if expected else [])
    dates = {d for d in days if (start is None or start <= d) and (end is None or d <= end)}
    for sid in expected:
        assert book.observation_dates([sid]) == dates
    if expected:
        assert list(book.same_day_rates("USD", "GBP", "seed")) == [(d, pytest.approx(0.75)) for d in sorted(dates)]


def test_spot_lookup_skips_old_history(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "fx.db")
    db.ingest(Batch(source="seed", points=(Point("EUR/USD", DAY, "seed", "fx_rate", 1.2),)))
    store = ReadStore.open(db.path)

    def lookup_work() -> int:
        # Count groups of VM instructions instead of comparing wall-clock timings or planner text.
        ticks = 0

        def tick() -> int:
            nonlocal ticks
            ticks += 1
            return 0

        with closing(store._connect()) as conn:
            conn.set_progress_handler(tick, 100)
            assert store.fx_rate("EUR", "USD", DAY, _conn=conn) == (1.2, DAY, "seed")
        return ticks

    initial = lookup_work()
    db.ingest(
        Batch(
            source="seed",
            points=tuple(Point("EUR/USD", DAY - timedelta(days=i), "seed", "fx_rate", 1.1) for i in range(30, 1030)),
        )
    )
    assert lookup_work() <= initial + 10
