"""A split refresh replaces history only when it can account for every existing price."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from eod_market_data import (
    Bar,
    BasisMismatchError,
    Batch,
    CorporateAction,
    Instrument,
    MarketDB,
    ProviderSchemaError,
    ReadStore,
    ReplaceWindow,
    ValidationError,
    cli,
)
from eod_market_data.calendars import WeekdaySessionCalendar
from eod_market_data.sources.base import FetchTarget, FetchTask
from eod_market_data.sources.yfinance import YFinanceSource

CALENDAR = WeekdaySessionCalendar()
DAYS = CALENDAR.sessions_in_range("XNYS", date(2024, 6, 1), date(2024, 9, 9))[-48:]
SPLIT = DAYS[-1]
NOW = datetime(2024, 9, 10, tzinfo=UTC)
SYMBOL = "XNAS:DEMO"


def seed(path, days, symbols=(SYMBOL,)):
    db = MarketDB(path)
    db.ingest(
        Batch(
            source="seed",
            instruments=tuple(
                Instrument(s, "equity", "currency", "USD", "XNYS", meta={"sources": {"yfinance": s}}) for s in symbols
            ),
            bars=tuple(Bar(s, d, "yfinance", 100, "split_adjusted") for s in symbols for d in days),
            actions=tuple(
                CorporateAction(s, days[0], "dividend", "yfinance", amount=1.25, currency="USD") for s in symbols
            ),
        )
    )
    return db


def snapshot(path, symbol=SYMBOL):
    store = ReadStore.open(path)
    return store.raw_bars(symbol), store.actions(symbol)


def frame(days, ratio=2.0):
    return pd.DataFrame(
        {"Close": [50.0] * len(days), "Stock Splits": [ratio if d == SPLIT else 0 for d in days]},
        index=pd.to_datetime(days),
    )


def sync(path, monkeypatch, capsys, download):
    monkeypatch.setattr(cli, "default_calendar", WeekdaySessionCalendar)
    monkeypatch.setattr(
        cli, "_builtin_source", lambda name, cal: YFinanceSource(calendar=cal, download_fn=download, now_fn=lambda: NOW)
    )
    rc = cli.main(["sync", "--db", str(path), "--source", "yfinance", "--end", SPLIT.isoformat(), "--workers", "1"])
    return rc, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("empty", ProviderSchemaError),
        ("missing-split", ProviderSchemaError),
        ("changed-ratio", ProviderSchemaError),
        ("lost-short-close", ProviderSchemaError),
        ("missing-old-date", ValidationError),
        ("other-provider", ValidationError),
        ("invalid-ratio", ProviderSchemaError),
        ("negative-ratio", ProviderSchemaError),
        ("conflict", ProviderSchemaError),
    ],
)
def test_sync_refuses_incomplete_refresh(tmp_path, monkeypatch, capsys, case, error):
    path = tmp_path / "prices.db"
    stored = DAYS[:-2] if case == "lost-short-close" else DAYS[:-1]
    seed(path, stored)
    before = snapshot(path)
    requested = []

    def download(symbol, start, end):
        requested.append(start)
        if start != DAYS[0]:
            return frame(DAYS[len(stored) :], {"invalid-ratio": float("inf"), "negative-ratio": -1}.get(case, 2))
        if case == "conflict":
            return pd.concat([frame(DAYS), frame([SPLIT], 4)])
        if case == "empty":
            return frame([])
        if case == "lost-short-close":
            return frame([*stored, SPLIT])
        if case == "missing-old-date":
            return frame([d for d in DAYS if d != DAYS[5]])  # Outside the CLI's 30-day lookback.
        if case == "other-provider":
            return frame(DAYS)
        return frame(DAYS, 0 if case == "missing-split" else 4)

    if case == "other-provider":
        fetch = YFinanceSource.fetch

        def mixed_provider(self, task):
            batch = fetch(self, task)
            bars = tuple(replace(b, provider="nasdaq") if b.trade_date == DAYS[5] else b for b in batch.bars)
            return replace(batch, bars=bars)

        monkeypatch.setattr(YFinanceSource, "fetch", mixed_provider)

    rc, report = sync(path, monkeypatch, capsys, download)
    assert requested == ([SPLIT] if case in {"invalid-ratio", "negative-ratio"} else [DAYS[len(stored)], DAYS[0]])
    assert rc == 1 and not report["ok"] and report["failed_sources"] == ["yfinance"]
    health = ReadStore.open(path).source_health()["yfinance"]
    assert health["last_error_code"] == error.code and health["consecutive_failures"] == 1
    assert snapshot(path) == before


def test_split_without_history_or_closes_is_not_a_replacement():
    df = frame([SPLIT])
    df["Close"] = float("nan")
    source = YFinanceSource(download_fn=lambda *args: df, now_fn=lambda: NOW)
    task = FetchTask("yfinance", (FetchTarget(SYMBOL, SYMBOL),), SPLIT, SPLIT)
    with pytest.raises(ProviderSchemaError):
        source.fetch(task)


def test_complete_refresh_and_repeat(tmp_path, monkeypatch, capsys):
    path = tmp_path / "prices.db"
    seed(path, DAYS[:-1])

    def download(symbol, start, end):
        return frame([d for d in DAYS if d >= start])

    rc, report = sync(path, monkeypatch, capsys, download)
    assert rc == 0 and report["ok"] and not report["failed_sources"]
    bars, actions = snapshot(path)
    assert [(b.trade_date, b.close) for b in bars] == [(d, 50) for d in DAYS]
    assert [(a.action_date, a.ratio_num, a.ratio_den) for a in actions if a.kind == "split"] == [(SPLIT, 2, 1)]
    assert len(actions) == 2
    assert ReadStore.open(path).source_health()["yfinance"]["consecutive_failures"] == 0
    rc, report = sync(path, monkeypatch, capsys, download)
    assert rc == 0 and report["sources"]["yfinance"]["tasks"] == 0
    assert snapshot(path) == (bars, actions)

    # Replay the full response even though the planner has nothing left to request.
    source = YFinanceSource(download_fn=download, now_fn=lambda: NOW)
    task = FetchTask("yfinance", (FetchTarget(SYMBOL, SYMBOL),), DAYS[0], SPLIT)
    MarketDB(path).ingest(source.fetch(task))
    assert snapshot(path) == (bars, actions)


def test_sparse_history_and_symbol_isolation(tmp_path, monkeypatch, capsys):
    path = tmp_path / "prices.db"
    sparse = [DAYS[i] for i in (0, 12, 25, 40)]
    other = "XNAS:SECOND"
    seed(path, sparse, (SYMBOL, other))
    before = snapshot(path, other)

    def download(symbol, start, end):
        if start != DAYS[0]:
            return frame([SPLIT])
        return frame([*sparse, SPLIT] if symbol == SYMBOL else [*sparse[1:], SPLIT])

    rc, report = sync(path, monkeypatch, capsys, download)
    assert rc == 1 and report["failed_sources"] == ["yfinance"]
    assert [(b.trade_date, b.close) for b in snapshot(path)[0]] == [(d, 50) for d in [*sparse, SPLIT]]
    assert snapshot(path, other) == before


@pytest.mark.parametrize("case", ["empty", "outside", "inside", "other-provider", "wrong-basis", "mixed-basis"])
def test_direct_ingest_validates_each_window_before_replacing_any(tmp_path, case):
    path = tmp_path / "prices.db"
    other = "XNAS:SECOND"
    d1, d2, d3, d4 = DAYS[:4]
    db = seed(path, [d1, d2], (SYMBOL, other))
    before = [snapshot(path, s) for s in (SYMBOL, other)]
    first = [Bar(SYMBOL, d, "yfinance", 50, "split_adjusted") for d in (d1, d2)]
    second = [Bar(other, d, "yfinance", 50, "split_adjusted") for d in (d1, d2)]
    if case == "empty":
        second = []
    elif case in ("outside", "inside"):
        second[1] = Bar(other, d4 if case == "outside" else d3, "yfinance", 50, "split_adjusted")
    elif case == "other-provider":
        second[1] = Bar(other, d2, "nasdaq", 50, "unadjusted")
    elif case == "wrong-basis":
        second = [Bar(other, d, "yfinance", 50, "unadjusted") for d in (d1, d2)]
    else:
        second[1] = Bar(other, d2, "yfinance", 50, "unadjusted")
    windows = tuple(ReplaceWindow(s, "yfinance", d1, d3) for s in (SYMBOL, other))
    with pytest.raises(BasisMismatchError if case.endswith("basis") else ValidationError):
        db.ingest(Batch(source="import", bars=tuple(first + second), replace_windows=windows))
    assert [snapshot(path, s) for s in (SYMBOL, other)] == before


def test_other_providers_can_still_correct_history(tmp_path):
    path = tmp_path / "prices.db"
    db = seed(path, DAYS[:2])
    db.ingest(Batch(source="seed", bars=tuple(Bar(SYMBOL, d, "lse", 10, "unadjusted") for d in DAYS[:2])))
    result = db.ingest(
        Batch(
            source="correction",
            bars=(Bar(SYMBOL, DAYS[1], "lse", 11, "unadjusted"),),
            replace_windows=(ReplaceWindow(SYMBOL, "lse", DAYS[0], DAYS[1]),),
        )
    )
    assert (result.bars_replaced, result.bars_upserted) == (2, 1)
    assert [(b.trade_date, b.close) for b in ReadStore.open(path).raw_bars(SYMBOL, provider="lse")] == [(DAYS[1], 11)]
