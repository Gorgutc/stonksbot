import sqlite3
from decimal import Decimal

import pytest

from stonksbot.data.moex_iss import Quotation
from stonksbot.data.quality import (
    detect_close_divergences,
    detect_duplicate_bar_timestamps,
    mark_stale_latest_candle,
    update_instrument_liquidity_stats,
)
from stonksbot.data.store import CandleSnapshot, read_latest_candles, store_candle_snapshot
from stonksbot.db import bootstrap_database


def _connection_with_share() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    bootstrap_database(connection, now_ms=0)
    connection.execute(
        """
        INSERT INTO instrument_reference (
          instrument_uid, ticker, instrument_kind, is_tradable, lot,
          min_price_increment_units, min_price_increment_nano, whitelist_status,
          source, source_version, as_of
        )
        VALUES ('uid-sber', 'SBER', 'share', 1, 10, 0, 10000000, 'approved', 'moex_iss', 1, 0)
        """
    )
    return connection


def _candle(
    ts: int,
    *,
    source: str = "moex_iss",
    close_units: int = 100,
    source_version: int = 1,
    as_of: int | None = None,
) -> CandleSnapshot:
    return CandleSnapshot(
        instrument_uid="uid-sber",
        ts=ts,
        source_version=source_version,
        open=Quotation(close_units, 0),
        high=Quotation(close_units + 1, 0),
        low=Quotation(close_units - 1, 0),
        close=Quotation(close_units, 0),
        volume=1000,
        source=source,
        as_of=ts if as_of is None else as_of,
    )


def test_close_divergence_detector_records_persistent_conflict_and_skip() -> None:
    connection = _connection_with_share()
    store_candle_snapshot(connection, _candle(10, source="moex_iss", close_units=100, as_of=10))
    store_candle_snapshot(
        connection,
        _candle(10, source="tinvest", close_units=101, source_version=2, as_of=11),
    )

    conflicts = detect_close_divergences(
        connection,
        instrument_uid="uid-sber",
        decision_ts=20,
        as_of=20,
        threshold_pct=Decimal("0.5"),
    )

    assert len(conflicts) == 1
    assert conflicts[0].ts == 10
    assert conflicts[0].kind == "close_divergence"
    assert (
        connection.execute(
            "SELECT data_status FROM instrument_reference WHERE instrument_uid = 'uid-sber'"
        ).fetchone()
        == ("data_conflict",)
    )
    assert (
        connection.execute("SELECT decision, reason FROM signals").fetchone()
        == ("skipped", "data_conflict")
    )


def test_close_divergence_detector_ignores_future_as_of_versions() -> None:
    connection = _connection_with_share()
    store_candle_snapshot(connection, _candle(10, source="moex_iss", close_units=100, as_of=10))
    store_candle_snapshot(
        connection,
        _candle(10, source="tinvest", close_units=101, source_version=2, as_of=30),
    )

    conflicts = detect_close_divergences(
        connection,
        instrument_uid="uid-sber",
        decision_ts=20,
        as_of=20,
        threshold_pct=Decimal("0.5"),
    )

    assert conflicts == ()
    assert connection.execute("SELECT COUNT(*) FROM data_conflicts").fetchone() == (0,)


def test_close_divergence_detector_ignores_future_bar_labels() -> None:
    connection = _connection_with_share()
    store_candle_snapshot(connection, _candle(30, source="moex_iss", close_units=100, as_of=10))
    store_candle_snapshot(
        connection,
        _candle(30, source="tinvest", close_units=101, source_version=2, as_of=11),
    )

    conflicts = detect_close_divergences(
        connection,
        instrument_uid="uid-sber",
        decision_ts=20,
        as_of=20,
        threshold_pct=Decimal("0.5"),
    )

    assert conflicts == ()
    assert connection.execute("SELECT COUNT(*) FROM data_conflicts").fetchone() == (0,)


def test_duplicate_bar_detector_records_conflict_without_storing_ambiguous_rows() -> None:
    connection = _connection_with_share()

    conflicts = detect_duplicate_bar_timestamps(
        connection,
        instrument_uid="uid-sber",
        candles=[_candle(10), _candle(10, close_units=101)],
        as_of=20,
    )

    assert len(conflicts) == 1
    assert conflicts[0].kind == "duplicate_bar"
    assert connection.execute("SELECT COUNT(*) FROM candles").fetchone() == (0,)
    assert (
        connection.execute("SELECT kind, resolved FROM data_conflicts").fetchone()
        == ("duplicate_bar", 0)
    )


def test_staleness_detector_marks_latest_bar_older_than_expected_session() -> None:
    connection = _connection_with_share()
    store_candle_snapshot(connection, _candle(10, close_units=100))

    stale = mark_stale_latest_candle(
        connection,
        instrument_uid="uid-sber",
        expected_latest_ts=20,
        decision_ts=30,
    )

    assert stale is True
    assert read_latest_candles(connection, instrument_uid="uid-sber", decision_ts=30) == []
    exit_read = read_latest_candles(
        connection, instrument_uid="uid-sber", decision_ts=30, entry_safe=False
    )
    assert [(candle.ts, candle.is_stale) for candle in exit_read] == [(10, True)]


def test_staleness_detector_ignores_future_labeled_candles_when_marking_stale() -> None:
    connection = _connection_with_share()
    store_candle_snapshot(connection, _candle(10, close_units=100, as_of=10))
    store_candle_snapshot(connection, _candle(30, close_units=100, as_of=11))

    stale = mark_stale_latest_candle(
        connection,
        instrument_uid="uid-sber",
        expected_latest_ts=20,
        decision_ts=20,
    )

    assert stale is True
    assert read_latest_candles(connection, instrument_uid="uid-sber", decision_ts=20) == []
    exit_read = read_latest_candles(
        connection, instrument_uid="uid-sber", decision_ts=20, entry_safe=False
    )
    assert [(candle.ts, candle.is_stale) for candle in exit_read] == [(10, True)]


def test_liquidity_stats_update_uses_canonical_column_names_and_bumps_version() -> None:
    connection = _connection_with_share()

    update_instrument_liquidity_stats(
        connection,
        instrument_uid="uid-sber",
        avg_turnover_rub=60_000_000,
        spread_bps=4,
        as_of=50,
    )

    assert (
        connection.execute(
            """
            SELECT avg_turnover_rub, spread_bps, source_version, as_of
            FROM instrument_reference
            WHERE instrument_uid = 'uid-sber'
            """
        ).fetchone()
        == (60_000_000, 4, 2, 50)
    )


def test_liquidity_stats_reject_negative_values() -> None:
    connection = _connection_with_share()

    with pytest.raises(ValueError, match="avg_turnover_rub"):
        update_instrument_liquidity_stats(
            connection,
            instrument_uid="uid-sber",
            avg_turnover_rub=-1,
            spread_bps=4,
            as_of=50,
        )
