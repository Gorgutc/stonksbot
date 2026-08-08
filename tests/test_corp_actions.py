"""Tests for ``stonksbot.data.corp_actions`` — split adjustment + ticker history."""

from __future__ import annotations

import json
import sqlite3

import pytest

from stonksbot.data.corp_actions import (
    ChangeoverRecord,
    CorpActionsFullResult,
    CorpActionsResult,
    SplitRatio,
    SplitRecord,
    apply_split_adjustment,
    compute_split_ratios,
    loads_changeovers,
    loads_splits,
    run_corp_actions,
    stitch_ticker_history,
)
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


def _insert_candle(
    conn: sqlite3.Connection,
    ts: int,
    close_units: int = 100,
    adjusted: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO candles (
          instrument_uid, interval, ts, source_version,
          open_units, open_nano, high_units, high_nano,
          low_units, low_nano, close_units, close_nano,
          volume, is_complete, is_stale, adjusted, source, as_of
        ) VALUES (
          'uid-SBER', '1day', ?, 1,
          100, 0, 105, 0, 99, 0,
          ?, 0, 1000, 1, 0, ?, 'moex_iss', 1699920000000
        )
        """,
        (ts, close_units, adjusted),
    )


def _now_ms() -> int:
    return 1699920000000 + 8_000_000


_MS_PER_DAY = 86_400_000
_BASE = 1699920000000  # midnight-aligned base


# ---------------------------------------------------------------------------
# Split parsing
# ---------------------------------------------------------------------------


class TestLoadsSplits:
    def test_parses_valid_payload(self) -> None:
        payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [
                        ["2020-06-15", "SBER", 1, 5],
                        ["2022-03-01", "SBER", 2, 1],
                    ],
                }
            }
        )
        records = loads_splits(payload)
        assert len(records) == 2
        assert records[0].secid == "SBER"
        assert records[0].before == 1
        assert records[0].after == 5
        assert records[1].before == 2
        assert records[1].after == 1

    def test_empty_data(self) -> None:
        payload = json.dumps({"splits": {"columns": [], "data": []}})
        records = loads_splits(payload)
        assert records == []

    def test_missing_table_raises(self) -> None:
        payload = json.dumps({"other": {}})
        with pytest.raises(ValueError, match="missing 'splits' table"):
            loads_splits(payload)

    def test_missing_columns_raises(self) -> None:
        payload = json.dumps(
            {"splits": {"columns": ["tradedate"], "data": [["2020-01-01"]]}}
        )
        with pytest.raises(ValueError, match="missing columns"):
            loads_splits(payload)

    def test_zero_before_raises(self) -> None:
        payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "SBER", 0, 1]],
                }
            }
        )
        with pytest.raises(ValueError, match="positive int"):
            loads_splits(payload)

    def test_negative_after_raises(self) -> None:
        payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "SBER", 1, -1]],
                }
            }
        )
        with pytest.raises(ValueError, match="positive int"):
            loads_splits(payload)


# ---------------------------------------------------------------------------
# Changeover parsing
# ---------------------------------------------------------------------------


class TestLoadsChangeovers:
    def test_parses_valid_payload(self) -> None:
        payload = json.dumps(
            {
                "changeover": {
                    "columns": ["fromsecid", "tosecid", "tradedate"],
                    "data": [["TCSG", "T", "2024-07-01"]],
                }
            }
        )
        records = loads_changeovers(payload)
        assert len(records) == 1
        assert records[0].from_secid == "TCSG"
        assert records[0].to_secid == "T"

    def test_self_reference_skipped(self) -> None:
        payload = json.dumps(
            {
                "changeover": {
                    "columns": ["fromsecid", "tosecid", "tradedate"],
                    "data": [["ABC", "ABC", "2024-01-01"]],
                }
            }
        )
        records = loads_changeovers(payload)
        assert records == []

    def test_missing_table_raises(self) -> None:
        payload = json.dumps({"other": {}})
        with pytest.raises(ValueError, match="missing 'changeover' table"):
            loads_changeovers(payload)


# ---------------------------------------------------------------------------
# Split ratio computation
# ---------------------------------------------------------------------------


class TestComputeSplitRatios:
    def test_single_split(self) -> None:
        splits = (SplitRecord("SBER", _BASE, 1, 5),)
        ratios = compute_split_ratios(splits)
        assert len(ratios) == 1
        assert ratios[0].secid == "SBER"
        assert ratios[0].cumulative_ratio_numerator == 1
        assert ratios[0].cumulative_ratio_denominator == 5

    def test_two_splits_same_secid(self) -> None:
        """1:5 then 2:1 → cumulative 2/5."""
        splits = (
            SplitRecord("SBER", _BASE, 1, 5),
            SplitRecord("SBER", _BASE + _MS_PER_DAY, 2, 1),
        )
        ratios = compute_split_ratios(splits)
        assert len(ratios) == 2
        # First split: 1/5
        assert ratios[0].cumulative_ratio_numerator == 1
        assert ratios[0].cumulative_ratio_denominator == 5
        # Second split: (1×2)/(5×1) = 2/5
        assert ratios[1].cumulative_ratio_numerator == 2
        assert ratios[1].cumulative_ratio_denominator == 5

    def test_gcd_reduction(self) -> None:
        """6:4 reduces to 3:2."""
        splits = (SplitRecord("SBER", _BASE, 6, 4),)
        ratios = compute_split_ratios(splits)
        assert ratios[0].cumulative_ratio_numerator == 3
        assert ratios[0].cumulative_ratio_denominator == 2

    def test_multiple_secids(self) -> None:
        splits = (
            SplitRecord("A", _BASE, 1, 2),
            SplitRecord("B", _BASE, 1, 3),
        )
        ratios = compute_split_ratios(splits)
        assert len(ratios) == 2
        secids = [r.secid for r in ratios]
        assert secids == ["A", "B"]

    def test_empty_splits(self) -> None:
        assert compute_split_ratios(()) == ()


# ---------------------------------------------------------------------------
# apply_split_adjustment
# ---------------------------------------------------------------------------


class TestApplySplitAdjustment:
    def test_basic_adjustment(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()

        # Insert candles: one before split, one after.
        split_date = _BASE + _MS_PER_DAY * 5
        _insert_candle(conn, _BASE + _MS_PER_DAY * 2, adjusted=0)  # before
        _insert_candle(conn, split_date + _MS_PER_DAY, adjusted=0)  # after

        ratios = (SplitRatio("SBER", split_date, 1, 5),)
        result = apply_split_adjustment(
            conn,
            instrument_uid="uid-SBER",
            ratios=ratios,
            as_of=now,
        )
        conn.commit()

        assert isinstance(result, CorpActionsResult)
        assert result.instrument_uid == "uid-SBER"
        assert result.adjusted_count == 1
        assert len(result.ratios_applied) == 1

        # Verify DB: only the earlier candle is adjusted.
        rows = conn.execute(
            "SELECT ts, adjusted FROM candles WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchall()
        rows_sorted = sorted(rows, key=lambda r: r[0])
        assert rows_sorted[0] == (_BASE + _MS_PER_DAY * 2, 1)
        assert rows_sorted[1][1] == 0  # after split: not adjusted

    def test_idempotent(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        split_date = _BASE + _MS_PER_DAY * 5
        _insert_candle(conn, _BASE + _MS_PER_DAY * 2, adjusted=0)

        ratios = (SplitRatio("SBER", split_date, 1, 5),)
        r1 = apply_split_adjustment(conn, instrument_uid="uid-SBER", ratios=ratios, as_of=now)
        conn.commit()
        assert r1.adjusted_count == 1

        r2 = apply_split_adjustment(conn, instrument_uid="uid-SBER", ratios=ratios, as_of=now)
        conn.commit()
        # Second run should find already-adjusted bar, count=0.
        assert r2.adjusted_count == 0

    def test_no_ratios_raises(self) -> None:
        conn = _bootstrap_db()
        with pytest.raises(ValueError, match="non-empty"):
            apply_split_adjustment(
                conn,
                instrument_uid="uid-SBER",
                ratios=(),
                as_of=_now_ms(),
            )

    def test_unknown_instrument_raises(self) -> None:
        conn = _bootstrap_db()
        ratios = (SplitRatio("SBER", _BASE + _MS_PER_DAY, 1, 5),)
        with pytest.raises(ValueError, match="no share instrument_reference"):
            apply_split_adjustment(
                conn,
                instrument_uid="uid-UNKNOWN",
                ratios=ratios,
                as_of=_now_ms(),
            )

    def test_mixed_secids_raises(self) -> None:
        conn = _bootstrap_db()
        ratios = (
            SplitRatio("SBER", _BASE + _MS_PER_DAY, 1, 5),
            SplitRatio("VTBR", _BASE + _MS_PER_DAY * 2, 1, 2),
        )
        with pytest.raises(ValueError, match="same secid"):
            apply_split_adjustment(
                conn,
                instrument_uid="uid-SBER",
                ratios=ratios,
                as_of=_now_ms(),
            )

    def test_audit_journal_entry(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        split_date = _BASE + _MS_PER_DAY * 5
        ratios = (SplitRatio("SBER", split_date, 1, 5),)
        apply_split_adjustment(conn, instrument_uid="uid-SBER", ratios=ratios, as_of=now)
        conn.commit()

        rows = conn.execute("SELECT event, detail FROM audit_journal").fetchall()
        assert len(rows) >= 1
        event, detail = rows[0]
        assert event == "split_adjustment"
        parsed = json.loads(detail)
        assert parsed["instrument_uid"] == "uid-SBER"
        assert parsed["ratios"][0]["numerator"] == 1
        assert parsed["ratios"][0]["denominator"] == 5


# ---------------------------------------------------------------------------
# stitch_ticker_history
# ---------------------------------------------------------------------------


class TestStitchTickerHistory:
    def test_basic_stitch(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()

        changeovers = (
            ChangeoverRecord("TCSG", "SBER", _BASE + _MS_PER_DAY * 10),
        )
        result = stitch_ticker_history(
            conn,
            instrument_uid="uid-SBER",
            changeovers=changeovers,
            as_of=now,
        )
        conn.commit()

        assert len(result) == 1
        assert result[0] == ("TCSG", "SBER", _BASE + _MS_PER_DAY * 10)

        # Verify identifier_history in DB.
        ref = conn.execute(
            "SELECT identifier_history FROM instrument_reference WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert ref is not None
        history = json.loads(str(ref[0]))
        assert len(history) == 1
        assert history[0][0] == "TCSG"
        assert history[0][1] == "SBER"

    def test_idempotent_skip(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        co = ChangeoverRecord("TCSG", "SBER", _BASE + _MS_PER_DAY * 10)

        r1 = stitch_ticker_history(conn, instrument_uid="uid-SBER", changeovers=(co,), as_of=now)
        conn.commit()
        assert len(r1) == 1

        r2 = stitch_ticker_history(conn, instrument_uid="uid-SBER", changeovers=(co,), as_of=now)
        conn.commit()
        # Idempotent: second call returns same result, no new entry.
        assert len(r2) == 1

    def test_multiple_changeovers_sorted(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        # Chain: DEF→XYZ→SBER (instrument ticker is SBER).
        changeovers = (
            ChangeoverRecord("XYZ", "SBER", _BASE + _MS_PER_DAY * 20),
            ChangeoverRecord("DEF", "XYZ", _BASE + _MS_PER_DAY * 5),
        )
        result = stitch_ticker_history(
            conn,
            instrument_uid="uid-SBER",
            changeovers=changeovers,
            as_of=now,
        )
        conn.commit()

        # Sorted by date: DEF→XYZ first, then XYZ→SBER.
        assert len(result) == 2
        assert result[0][0] == "DEF"
        assert result[1][0] == "XYZ"

    def test_no_matching_changeover(self) -> None:
        conn = _bootstrap_db()
        now = _now_ms()
        changeovers = (
            ChangeoverRecord("QQQQ", "RRRR", _BASE),
        )
        result = stitch_ticker_history(
            conn,
            instrument_uid="uid-SBER",
            changeovers=changeovers,
            as_of=now,
        )
        conn.commit()
        assert result == ()

    def test_empty_changeovers_raises(self) -> None:
        conn = _bootstrap_db()
        with pytest.raises(ValueError, match="non-empty"):
            stitch_ticker_history(
                conn,
                instrument_uid="uid-SBER",
                changeovers=(),
                as_of=_now_ms(),
            )

    def test_unknown_instrument_raises(self) -> None:
        conn = _bootstrap_db()
        changeovers = (ChangeoverRecord("A", "B", _BASE),)
        with pytest.raises(ValueError, match="no share instrument_reference"):
            stitch_ticker_history(
                conn,
                instrument_uid="uid-UNKNOWN",
                changeovers=changeovers,
                as_of=_now_ms(),
            )


# ---------------------------------------------------------------------------
# run_corp_actions pipeline driver
# ---------------------------------------------------------------------------


class TestRunCorpActions:
    """Integration tests for the full corp-actions pipeline."""

    def _make_db_with_sber(self) -> sqlite3.Connection:
        conn = _bootstrap_db()
        # Split date in the payload: 2020-01-01 → 1577836800000
        split_epoch_ms = 1577836800000
        _insert_candle(conn, split_epoch_ms - _MS_PER_DAY, adjusted=0)  # before split
        _insert_candle(conn, split_epoch_ms + _MS_PER_DAY, adjusted=0)  # after split
        conn.commit()
        return conn

    def test_full_pipeline_with_mocked_fetch(self) -> None:
        """Splits + changeovers → adjust candles + stitch history."""
        conn = self._make_db_with_sber()
        now = _now_ms()

        splits_payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "SBER", 1, 5]],
                }
            }
        )
        co_payload = json.dumps(
            {
                "changeover": {
                    "columns": ["fromsecid", "tosecid", "tradedate"],
                    "data": [["SBER_OLD", "SBER", "2024-01-15"]],
                }
            }
        )

        def read_splits(_url: str) -> str:
            return splits_payload

        def read_changeovers(_url: str) -> str:
            return co_payload

        result = run_corp_actions(
            conn,
            instrument_uids=["uid-SBER"],
            as_of=now,
            read_splits=read_splits,
            read_changeovers=read_changeovers,
        )
        conn.commit()

        assert isinstance(result, CorpActionsFullResult)
        assert result.splits_fetched == 1
        assert result.changeovers_fetched == 1
        assert len(result.split_adjustments) == 1
        assert result.split_adjustments[0].adjusted_count == 1
        assert len(result.ticker_stitches) == 1
        # _parse_epoch_ms("2024-01-15") → epoch-ms; verify the values match.
        expected_date_ms = 1705276800000
        assert result.ticker_stitches[0] == ("SBER_OLD", "SBER", expected_date_ms)
        # And it's a flat list of transitions (one per instrument).
        assert len(result.ticker_stitches) == 1

        # Verify DB: pre-split candle is adjusted.
        split_epoch_ms = 1577836800000
        pre_split_ts = split_epoch_ms - _MS_PER_DAY
        rows = conn.execute(
            "SELECT ts, adjusted FROM candles WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchall()
        rows_sorted = sorted(rows, key=lambda r: r[0])
        assert rows_sorted[0] == (pre_split_ts, 1)

    def test_empty_instrument_list_raises(self) -> None:
        conn = _bootstrap_db()
        with pytest.raises(ValueError, match="non-empty"):
            run_corp_actions(
                conn,
                instrument_uids=[],
                as_of=_now_ms(),
            )

    def test_no_matching_splits_skips_adjustment(self) -> None:
        """Instrument without splits in the data → no adjustment, no error."""
        conn = self._make_db_with_sber()
        now = _now_ms()

        splits_payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "VTBR", 1, 2]],
                }
            }
        )
        co_payload = json.dumps({"changeover": {"columns": [], "data": []}})

        result = run_corp_actions(
            conn,
            instrument_uids=["uid-SBER"],
            as_of=now,
            read_splits=lambda _u: splits_payload,
            read_changeovers=lambda _u: co_payload,
        )
        conn.commit()

        assert result.splits_fetched == 1
        assert len(result.split_adjustments) == 0
        assert len(result.ticker_stitches) == 0

    def test_idempotent_pipeline_run(self) -> None:
        """Second run: already-adjusted bars → adjusted_count=0."""
        conn = self._make_db_with_sber()
        now = _now_ms()

        splits_payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "SBER", 1, 5]],
                }
            }
        )
        co_payload = json.dumps({"changeover": {"columns": [], "data": []}})

        r1 = run_corp_actions(
            conn,
            instrument_uids=["uid-SBER"],
            as_of=now,
            read_splits=lambda _u: splits_payload,
            read_changeovers=lambda _u: co_payload,
        )
        conn.commit()
        assert r1.split_adjustments[0].adjusted_count == 1

        r2 = run_corp_actions(
            conn,
            instrument_uids=["uid-SBER"],
            as_of=now,
            read_splits=lambda _u: splits_payload,
            read_changeovers=lambda _u: co_payload,
        )
        conn.commit()
        # Idempotent: second run finds already-adjusted bar.
        assert r2.split_adjustments[0].adjusted_count == 0

    def test_multiple_instruments(self) -> None:
        """Two instruments, one with split, one without."""
        conn = _bootstrap_db()
        now = _now_ms()

        # Add GAZP instrument with candles.
        conn.execute(
            """
            INSERT INTO instrument_reference (
              instrument_uid, ticker, instrument_kind, is_tradable,
              lot, min_price_increment_units, min_price_increment_nano,
              currency, trading_status, whitelist_status,
              data_status, source, source_version, as_of
            ) VALUES (
              'uid-GAZP', 'GAZP', 'share', 1, 10, 1, 0,
              'RUB', 'NORMAL_TRADING', 'approved',
              'ok', 'config', 1, 1699920000000
            )
            """,
        )
        _insert_candle.__defaults__ = (100, 0)  # reset defaults
        # Reuse helper with explicit uid via raw SQL.
        conn.execute(
            """
            INSERT INTO candles (
              instrument_uid, interval, ts, source_version,
              open_units, open_nano, high_units, high_nano,
              low_units, low_nano, close_units, close_nano,
              volume, is_complete, is_stale, adjusted, source, as_of
            ) VALUES (
              'uid-GAZP', '1day', ?, 1,
              100, 0, 105, 0, 99, 0,
              100, 0, 1000, 1, 0, 0, 'moex_iss', 1699920000000
            )
            """,
            (_BASE + _MS_PER_DAY * 2,),
        )
        conn.commit()

        splits_payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [
                        ["2020-01-01", "SBER", 1, 5],
                        ["2020-06-01", "GAZP", 1, 2],
                    ],
                }
            }
        )
        co_payload = json.dumps({"changeover": {"columns": [], "data": []}})

        result = run_corp_actions(
            conn,
            instrument_uids=["uid-SBER", "uid-GAZP"],
            as_of=now,
            read_splits=lambda _u: splits_payload,
            read_changeovers=lambda _u: co_payload,
        )
        conn.commit()

        assert result.splits_fetched == 2
        assert len(result.split_adjustments) == 2
        assert result.instruments_processed == 2

    def test_audit_journal_has_split_and_history_events(self) -> None:
        """Pipeline emits split_adjustment + ticker_history_update entries."""
        conn = self._make_db_with_sber()
        now = _now_ms()

        splits_payload = json.dumps(
            {
                "splits": {
                    "columns": ["tradedate", "secid", "before", "after"],
                    "data": [["2020-01-01", "SBER", 1, 5]],
                }
            }
        )
        co_payload = json.dumps(
            {
                "changeover": {
                    "columns": ["fromsecid", "tosecid", "tradedate"],
                    "data": [["SBER_OLD", "SBER", "2024-01-15"]],
                }
            }
        )

        run_corp_actions(
            conn,
            instrument_uids=["uid-SBER"],
            as_of=now,
            read_splits=lambda _u: splits_payload,
            read_changeovers=lambda _u: co_payload,
        )
        conn.commit()

        events = conn.execute("SELECT event FROM audit_journal").fetchall()
        events_list = [e[0] for e in events]
        assert "split_adjustment" in events_list
        assert "ticker_history_update" in events_list
