"""Tests for ``stonksbot.data.liquidity`` — turnover, spread, storage."""

from __future__ import annotations

import sqlite3

import pytest

from stonksbot.data import liquidity
from stonksbot.data.moex_iss import Quotation
from stonksbot.data.store import CandleSnapshot
from stonksbot.db import SCHEMA_VERSION

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
          'uid-SBER', 'SBER', 'share', 1, 10, 1, 0,
          'RUB', 'NORMAL_TRADING', 'approved',
          'ok', 'config', 1, 1699920000000
        )
        """
    )
    conn.commit()
    return conn


def _candle(
    close_units: int = 100,
    close_nano: int = 0,
    high_units: int = 105,
    high_nano: int = 0,
    low_units: int = 98,
    low_nano: int = 0,
    volume: int = 1_000_000,
) -> CandleSnapshot:
    return CandleSnapshot(
        instrument_uid="uid-SBER",
        ts=1699920000000,
        source_version=1,
        open=Quotation(100, 0),
        high=Quotation(high_units, high_nano),
        low=Quotation(low_units, low_nano),
        close=Quotation(close_units, close_nano),
        volume=volume,
        source="moex_iss",
        as_of=1699920000000,
    )


# ---------------------------------------------------------------------------
# LiquidityStats dataclass
# ---------------------------------------------------------------------------


class TestLiquidityStats:
    def test_is_frozen(self) -> None:
        stats = liquidity.LiquidityStats(avg_turnover_rub=100, spread_bps=50)
        with pytest.raises(AttributeError):  # frozen dataclass raises on mutation
            stats.avg_turnover_rub = 200

    def test_has_expected_fields(self) -> None:
        stats = liquidity.LiquidityStats(avg_turnover_rub=100, spread_bps=50)
        assert stats.avg_turnover_rub == 100
        assert stats.spread_bps == 50


# ---------------------------------------------------------------------------
# compute_avg_turnover_rub
# ---------------------------------------------------------------------------


class TestComputeAvgTurnoverRub:
    def test_single_candle(self) -> None:
        """Turnover = volume × close_price for one candle."""
        candle = _candle(close_units=100, volume=1_000_000)
        result = liquidity.compute_avg_turnover_rub([candle])
        # 1_000_000 × 100 RUB = 100_000_000 RUB = 100_000_000 × 10^9 nanos
        assert result == 1_000_000 * 100 * 1_000_000_000

    def test_multiple_candles_average(self) -> None:
        """Average turnover across multiple candles."""
        candles = [
            _candle(close_units=100, volume=1_000_000),
            _candle(close_units=200, volume=2_000_000),
        ]
        result = liquidity.compute_avg_turnover_rub(candles)
        # candle1: 1M × 100 = 100M RUB
        # candle2: 2M × 200 = 400M RUB
        # avg = 500M / 2 = 250M RUB
        expected = (1_000_000 * 100 + 2_000_000 * 200) // 2 * 1_000_000_000
        assert result == expected

    def test_with_nano_component(self) -> None:
        """Candles with non-zero nano component in close price."""
        candle = _candle(close_units=100, close_nano=500_000_000, volume=2_000_000)
        result = liquidity.compute_avg_turnover_rub([candle])
        # close = 100.5 RUB; turnover = 2M × 100.5 = 201M RUB
        expected = 2_000_000 * 100_500_000_000
        assert result == expected

    def test_empty_candles_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            liquidity.compute_avg_turnover_rub([])

    def test_negative_volume_raises(self) -> None:
        candle = _candle(volume=-1)
        with pytest.raises(ValueError, match="non-negative"):
            liquidity.compute_avg_turnover_rub([candle])

    def test_zero_volume_is_valid(self) -> None:
        """Zero volume is valid (no-trade day)."""
        candle = _candle(volume=0)
        result = liquidity.compute_avg_turnover_rub([candle])
        assert result == 0

    def test_floor_division(self) -> None:
        """Turnover average uses floor division."""
        candles = [
            _candle(close_units=100, volume=1),
            _candle(close_units=100, volume=2),
            _candle(close_units=100, volume=3),
        ]
        result = liquidity.compute_avg_turnover_rub(candles)
        # total = 1×100 + 2×100 + 3×100 = 600; avg = 600/3 = 200 RUB
        expected = 200 * 1_000_000_000
        assert result == expected


# ---------------------------------------------------------------------------
# compute_spread_bps
# ---------------------------------------------------------------------------


class TestComputeSpreadBps:
    def test_single_candle(self) -> None:
        """Spread = (high - low) / ((high + low) / 2) × 10000."""
        # high=105, low=95 → spread=10, mid=100 → 10/100 × 10000 = 1000 bps
        candle = _candle(high_units=105, low_units=95)
        result = liquidity.compute_spread_bps([candle])
        assert result == 1000

    def test_tight_spread(self) -> None:
        """Narrow spread ≈ 10 bps."""
        # high=100.01, low=99.99 → spread=0.02, mid=100.00 → 0.02/100 × 10000 = 2 bps
        candle = _candle(
            high_units=100, high_nano=10_000_000,
            low_units=99, low_nano=990_000_000,
        )
        result = liquidity.compute_spread_bps([candle])
        # spread_nanos = 100_010_000_000 - 99_990_000_000 = 20_000_000
        # mid_nanos = (100_010_000_000 + 99_990_000_000) // 2 = 100_000_000_000
        # bps = 20_000_000 × 10000 // 100_000_000_000 = 2
        assert result == 2

    def test_average_across_multiple_candles(self) -> None:
        """Average spread across multiple candles."""
        candles = [
            _candle(high_units=110, low_units=90),  # 20/100 × 10000 = 2000 bps
            _candle(high_units=105, low_units=95),  # 10/100 × 10000 = 1000 bps
        ]
        result = liquidity.compute_spread_bps(candles)
        assert result == (2000 + 1000) // 2

    def test_empty_candles_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            liquidity.compute_spread_bps([])

    def test_high_equals_low_raises(self) -> None:
        """Flat bar (high == low) raises."""
        candle = _candle(high_units=100, low_units=100)
        with pytest.raises(ValueError, match="high must be greater"):
            liquidity.compute_spread_bps([candle])

    def test_high_less_than_low_raises(self) -> None:
        """Inverted bar raises."""
        candle = _candle(high_units=90, low_units=100)
        with pytest.raises(ValueError, match="high must be greater"):
            liquidity.compute_spread_bps([candle])

    def test_zero_mid_returns_zero(self) -> None:
        """When high+low is zero (edge case), skip that bar."""
        candle = _candle(high_units=0, high_nano=1, low_units=0, low_nano=0, volume=0)
        # high=0.000000001, low=0 → mid=0.000000000 (floor) → skip
        # With 1 candle that skips, count=0 → return 0
        result = liquidity.compute_spread_bps([candle])
        assert result == 0

    def test_large_spread(self) -> None:
        """Wide spread (10%) = 10000 bps."""
        # high=110, low=90 → spread=20, mid=100 → 20/100 × 10000 = 2000 bps
        candle = _candle(high_units=110, low_units=90)
        result = liquidity.compute_spread_bps([candle])
        assert result == 2000


# ---------------------------------------------------------------------------
# update_liquidity_stats
# ---------------------------------------------------------------------------


class TestUpdateLiquidityStats:
    def test_persists_to_db(self) -> None:
        """Stats are written to instrument_reference."""
        conn = _bootstrap_db()
        liquidity.update_liquidity_stats(
            conn,
            instrument_uid="uid-SBER",
            avg_turnover_rub=100_000_000_000_000,
            spread_bps=50,
            as_of=1699920000000,
        )
        conn.commit()

        row = conn.execute(
            "SELECT avg_turnover_rub, spread_bps FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert row is not None
        assert row[0] == 100_000_000_000_000
        assert row[1] == 50

    def test_bumps_source_version(self) -> None:
        """Each call increments source_version."""
        conn = _bootstrap_db()
        initial_row = conn.execute(
            "SELECT source_version FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert initial_row is not None
        initial_version = initial_row[0]

        liquidity.update_liquidity_stats(
            conn,
            instrument_uid="uid-SBER",
            avg_turnover_rub=100,
            spread_bps=10,
            as_of=1699920000000,
        )
        conn.commit()

        new_row = conn.execute(
            "SELECT source_version FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert new_row is not None
        assert new_row[0] == initial_version + 1

    def test_unknown_instrument_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown instrument_uid"):
            liquidity.update_liquidity_stats(
                _bootstrap_db(),
                instrument_uid="uid-UNKNOWN",
                avg_turnover_rub=100,
                spread_bps=10,
                as_of=1699920000000,
            )

    def test_negative_turnover_raises(self) -> None:
        conn = _bootstrap_db()
        with pytest.raises(ValueError, match="non-negative"):
            liquidity.update_liquidity_stats(
                conn,
                instrument_uid="uid-SBER",
                avg_turnover_rub=-1,
                spread_bps=10,
                as_of=1699920000000,
            )

    def test_negative_spread_raises(self) -> None:
        conn = _bootstrap_db()
        with pytest.raises(ValueError, match="non-negative"):
            liquidity.update_liquidity_stats(
                conn,
                instrument_uid="uid-SBER",
                avg_turnover_rub=100,
                spread_bps=-1,
                as_of=1699920000000,
            )

    def test_zero_values_accepted(self) -> None:
        """Zero values are valid for illiquid instruments."""
        conn = _bootstrap_db()
        liquidity.update_liquidity_stats(
            conn,
            instrument_uid="uid-SBER",
            avg_turnover_rub=0,
            spread_bps=0,
            as_of=1699920000000,
        )
        conn.commit()
        row = conn.execute(
            "SELECT avg_turnover_rub, spread_bps FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert row is not None
        assert row[0] == 0
        assert row[1] == 0


# ---------------------------------------------------------------------------
# Integration: compute → update round-trip
# ---------------------------------------------------------------------------


class TestComputeAndUpdateRoundTrip:
    def test_full_pipeline(self) -> None:
        """Compute stats from candles, persist, read back."""
        conn = _bootstrap_db()

        candles = [
            _candle(close_units=100, volume=1_000_000),
            _candle(close_units=105, volume=1_200_000),
        ]

        avg_turnover = liquidity.compute_avg_turnover_rub(candles)
        spread = liquidity.compute_spread_bps(candles)

        # Sanity check: values are positive integers
        assert avg_turnover > 0
        assert spread > 0

        liquidity.update_liquidity_stats(
            conn,
            instrument_uid="uid-SBER",
            avg_turnover_rub=avg_turnover,
            spread_bps=spread,
            as_of=1699920000000,
        )
        conn.commit()

        # Verify via DB
        row = conn.execute(
            "SELECT avg_turnover_rub, spread_bps FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert row is not None
        assert row[0] == avg_turnover
        assert row[1] == spread
