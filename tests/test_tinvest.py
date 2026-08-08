"""Tests for ``stonksbot.data.tinvest`` — T-Invest share candle ingestion bridge."""

from __future__ import annotations

import sqlite3

import pytest

from stonksbot.data.calendar import TradingCalendar
from stonksbot.data.moex_iss import Quotation
from stonksbot.data.tinvest import (
    ShareIngestResult,
    TinvestCandle,
    ingest_share_candles,
)
from stonksbot.db import SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_quotation(units: int, nano: int = 0) -> Quotation:
    """Helper to build a ``Quotation``."""
    return Quotation(units=units, nano=nano)


def _make_candle(
    ts: int,
    open_units: int = 100,
    high_units: int = 105,
    low_units: int = 99,
    close_units: int = 103,
    volume: int = 1000,
    instrument_uid: str = "uid-001",
) -> TinvestCandle:
    """Helper to build a ``TinvestCandle``."""
    return TinvestCandle(
        instrument_uid=instrument_uid,
        ts=ts,
        open=_make_quotation(open_units),
        high=_make_quotation(high_units),
        low=_make_quotation(low_units),
        close=_make_quotation(close_units),
        volume=volume,
    )


def _bootstrap_db() -> sqlite3.Connection:
    """Create an in-memory SQLite DB with the project schema."""
    import stonksbot.db as db_mod
    conn = sqlite3.connect(":memory:")
    conn.executescript(db_mod.DDL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.execute(
        """
        INSERT INTO instrument_reference (
          instrument_uid, ticker, instrument_kind, is_tradable,
          lot, min_price_increment_units, min_price_increment_nano,
          currency, trading_status, whitelist_status,
          data_status, source, source_version, as_of
        ) VALUES (
          'uid-001', 'SBER', 'share', 1, 10, 1, 0,
          'RUB', 'NORMAL_TRADING', 'approved',
          'ok', 'config', 1, 1699920000000
        )
        """
    )
    conn.commit()
    return conn


def _now_ms() -> int:
    """Return a fixed epoch-ms timestamp for testing."""
    return 1699920000000 + 8_000_000  # base + 8s (non-midnight, for as_of/complete_before)


_MS_PER_DAY = 86_400_000


def _build_calendar(day_indices: tuple[int, ...]) -> TradingCalendar:
    """Build a ``TradingCalendar`` from a tuple of day offsets."""
    days = tuple(1699920000000 + _MS_PER_DAY * i for i in day_indices)
    return TradingCalendar(days=days)


# ---------------------------------------------------------------------------
# _validate_candle_batch
# ---------------------------------------------------------------------------


class TestValidateBatch:
    def test_empty_batch_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch

        with pytest.raises(ValueError, match="zero candles"):
            _validate_candle_batch([])

    def test_mixed_uid_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c1 = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
        )
        c2 = TinvestCandle(
            instrument_uid="uid-002",
            ts=1700006400000,
            open=_make_quotation(200),
            high=_make_quotation(210),
            low=_make_quotation(190),
            close=_make_quotation(205),
            volume=2000,
        )
        with pytest.raises(ValueError, match="inconsistent instrument_uid"):
            _vcb([c1, c2])

    def test_duplicate_ts_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        ts = 1699920000000
        c1 = TinvestCandle(
            instrument_uid="uid-001",
            ts=ts,
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
        )
        c2 = TinvestCandle(
            instrument_uid="uid-001",
            ts=ts,
            open=_make_quotation(110),
            high=_make_quotation(115),
            low=_make_quotation(105),
            close=_make_quotation(113),
            volume=2000,
        )
        with pytest.raises(ValueError, match="duplicate candle ts"):
            _vcb([c1, c2])

    def test_non_day_aligned_ts_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000001,  # not aligned to day boundary
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
        )
        with pytest.raises(ValueError, match="not a UTC-midnight day label"):
            _vcb([c])

    def test_negative_price_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(0),
            high=_make_quotation(105),
            low=_make_quotation(0),
            close=_make_quotation(103),
            volume=1000,
        )
        with pytest.raises(ValueError, match="must be positive"):
            _vcb([c])

    def test_nano_out_of_range_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(100, 1_000_000_000),  # too high
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
        )
        with pytest.raises(ValueError, match="nano must be in"):
            _vcb([c])

    def test_negative_volume_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=-1,
        )
        with pytest.raises(ValueError, match="non-negative"):
            _vcb([c])

    def test_wrong_source_raises(self) -> None:
        from stonksbot.data.tinvest import _validate_candle_batch as _vcb

        c = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
            source="moex_iss",
        )
        with pytest.raises(ValueError, match="unexpected source"):
            _vcb([c])


# ---------------------------------------------------------------------------
# _tinvest_to_snapshot
# ---------------------------------------------------------------------------


class TestTinvestToSnapshot:
    def test_snapshot_fields(self) -> None:
        from stonksbot.data.tinvest import _tinvest_to_snapshot

        candle = TinvestCandle(
            instrument_uid="uid-001",
            ts=1699920000000,
            open=_make_quotation(100),
            high=_make_quotation(105),
            low=_make_quotation(99),
            close=_make_quotation(103),
            volume=1000,
        )
        snap = _tinvest_to_snapshot(
            candle,
            source_version=1,
            as_of=1699920008000,
            is_complete=True,
        )
        assert snap.instrument_uid == "uid-001"
        assert snap.source == "tinvest"
        assert snap.source_version == 1
        assert snap.is_complete is True
        assert snap.is_stale is False
        assert snap.adjusted is False
        assert snap.open == candle.open
        assert snap.close == candle.close
        assert snap.volume == candle.volume


# ---------------------------------------------------------------------------
# ingest_share_candles — happy path
# ---------------------------------------------------------------------------


class TestIngestShareCandles:
    def test_basic_ingest(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY

        candles = [
            _make_candle(1699920000000, close_units=103),
            _make_candle(1700006400000, close_units=105),
        ]
        result = ingest_share_candles(
            conn,
            candles=candles,
            as_of=now,
            complete_before_ts=complete_before,
        )
        conn.commit()

        assert isinstance(result, ShareIngestResult)
        assert result.instrument_uid == "uid-001"
        assert result.source_version == 1
        assert result.stored == 2
        assert result.complete == 2
        assert result.incomplete == 0
        assert result.missing_bar_conflict_ids == ()
        assert result.duplicate_bar_conflict_ids == ()

        # Verify rows in DB.
        rows = conn.execute(
            "SELECT source, source_version, is_complete FROM candles "
            "WHERE instrument_uid = ?",
            ("uid-001",),
        ).fetchall()
        assert len(rows) == 2
        for src, ver, complete in rows:
            assert src == "tinvest"
            assert ver == 1
            assert complete == 1

    def test_version_increments(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY

        candles = [_make_candle(1699920000000)]

        r1 = ingest_share_candles(conn, candles=candles, as_of=now, complete_before_ts=complete_before)
        conn.commit()
        assert r1.source_version == 1

        r2 = ingest_share_candles(conn, candles=candles, as_of=now, complete_before_ts=complete_before)
        conn.commit()
        assert r2.source_version == 2

    def test_incomplete_bar(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        # complete_before is between the two candle timestamps.
        complete_before = 1699920000000 + _MS_PER_DAY // 2

        candles = [
            _make_candle(1699920000000, close_units=103),
            _make_candle(1700006400000, close_units=105),
        ]
        result = ingest_share_candles(
            conn,
            candles=candles,
            as_of=now,
            complete_before_ts=complete_before,
        )
        conn.commit()

        assert result.complete == 1
        assert result.incomplete == 1

        # Verify the incomplete bar is stored with is_complete=0.
        rows = conn.execute(
            "SELECT ts, is_complete FROM candles "
            "WHERE instrument_uid = ?",
            ("uid-001",),
        ).fetchall()
        rows_sorted = sorted(rows, key=lambda r: r[0])
        assert rows_sorted[0] == (1699920000000, 1)
        assert rows_sorted[1] == (1700006400000, 0)

    def test_empty_batch_raises(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        with pytest.raises(ValueError, match="zero candles"):
            ingest_share_candles(
                conn,
                candles=[],
                as_of=now,
                complete_before_ts=now + _MS_PER_DAY,
            )

    def test_wrong_complete_before_type_raises(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        candles = [_make_candle(1699920000000)]
        with pytest.raises(TypeError, match="complete_before_ts"):
            ingest_share_candles(
                conn,
                candles=candles,
                as_of=now,
                complete_before_ts="not_an_int",
            )

    def test_missing_bar_detection(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY * 10

        # Build a calendar with known trading days.
        cal = _build_calendar(tuple(range(10)))
        # Only provide candles for 2 days out of 10 expected.
        candles = [
            _make_candle(1699920000000, close_units=103),
            _make_candle(1700006400000, close_units=105),
        ]
        result = ingest_share_candles(
            conn,
            candles=candles,
            as_of=now,
            complete_before_ts=complete_before,
            calendar=cal,
        )
        conn.commit()

        assert result.stored == 2
        assert len(result.missing_bar_conflict_ids) == 8

    def test_window_bounds_used_for_scan(self) -> None:
        """When window_from_ts/window_till_ts are provided, the scan uses them."""
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY * 10

        # Provide candles starting at day 5, but window starts at day 0.
        candles = [
            _make_candle(1699920000000 + _MS_PER_DAY * 5, close_units=103),
        ]
        cal = _build_calendar(tuple(range(10)))
        result = ingest_share_candles(
            conn,
            candles=candles,
            as_of=now,
            complete_before_ts=complete_before,
            calendar=cal,
            window_from_ts=1699920000000,
            window_till_ts=1699920000000 + _MS_PER_DAY * 9,
        )
        conn.commit()

        # 9 missing bars (days 0-4, 6-9).
        assert len(result.missing_bar_conflict_ids) == 9

    def test_calendar_coverage_check(self) -> None:
        """Raise when calendar doesn't cover the scan window."""
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY * 100

        # Calendar only covers 5 days but window needs 10.
        cal = _build_calendar(tuple(range(5)))
        candles = [_make_candle(1699920000000, close_units=103)]
        with pytest.raises(ValueError, match="trading calendar does not cover"):
            ingest_share_candles(
                conn,
                candles=candles,
                as_of=now,
                complete_before_ts=complete_before,
                calendar=cal,
                window_from_ts=1699920000000,
                window_till_ts=1699920000000 + _MS_PER_DAY * 9,
            )

    def test_window_start_after_end_raises(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        candles = [_make_candle(1699920000000, close_units=103)]
        cal = _build_calendar(tuple(range(10)))
        with pytest.raises(ValueError, match="window_from_ts must not be after"):
            ingest_share_candles(
                conn,
                candles=candles,
                as_of=now,
                complete_before_ts=now + _MS_PER_DAY,
                calendar=cal,
                window_from_ts=1700006400000,
                window_till_ts=1699920000000,
            )


# ---------------------------------------------------------------------------
# Integration: entry-safe read after ingest
# ---------------------------------------------------------------------------


class TestEntrySafeRead:
    def test_incomplete_bar_excluded_from_entry_safe_read(self) -> None:
        """Bars with ``is_complete=0`` should not appear in entry-safe reads."""
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY

        candles = [
            _make_candle(1699920000000, close_units=103),
            _make_candle(1700006400000, close_units=105),
        ]
        ingest_share_candles(
            conn,
            candles=candles,
            as_of=now,
            complete_before_ts=complete_before,
        )
        conn.commit()

        # Entry-safe read (decision_ts = now, which is < complete_before).
        from stonksbot.data.store import read_latest_candles

        safe = read_latest_candles(
            conn,
            instrument_uid="uid-001",
            decision_ts=now,
            entry_safe=True,
        )
        # Only the complete bar should appear.
        assert len(safe) == 1
        assert safe[0].is_complete is True
        assert safe[0].ts == 1699920000000

    def test_latest_version_wins(self) -> None:
        """Higher source_version should win in latest-as-of reads."""
        conn = _bootstrap_db()
        now = _now_ms()
        complete_before = now + _MS_PER_DAY

        candles_v1 = [_make_candle(1699920000000, close_units=103)]
        ingest_share_candles(
            conn, candles=candles_v1, as_of=now, complete_before_ts=complete_before
        )
        conn.commit()

        candles_v2 = [_make_candle(1699920000000, close_units=110)]
        ingest_share_candles(
            conn, candles=candles_v2, as_of=now, complete_before_ts=complete_before
        )
        conn.commit()

        from stonksbot.data.store import read_latest_candles

        rows = read_latest_candles(
            conn,
            instrument_uid="uid-001",
            decision_ts=now,
            entry_safe=True,
        )
        assert len(rows) == 1
        assert rows[0].close.units == 110
