"""Tests for ``stonksbot.data.dividends`` — parsing, ingest, ex_date derivation."""

from __future__ import annotations

import json
import sqlite3

import pytest

from stonksbot.data.calendar import TradingCalendar
from stonksbot.data.dividends import (
    DividendRecord,
    _dividend_amount_to_quotation,
    _parse_moex_iss_dividends_payload,
    _parse_tinvest_payload,
    ingest_dividends,
    loads_dividends,
)
from stonksbot.data.moex_iss import Quotation
from stonksbot.data.store import read_dividends_known_as_of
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


def _make_calendar(*days_utc: int) -> TradingCalendar:
    """Build a TradingCalendar from explicit epoch-ms UTC day labels."""
    normalized = sorted(set(days_utc))
    return TradingCalendar(days=tuple(normalized))


def _now_ms() -> int:
    return 1699920000000 + 8_000_000


def _ts(day_offset: int = 0) -> int:
    """Epoch-ms for a UTC-midnight day (day_offset days from base)."""
    _MS_PER_DAY = 86_400_000
    _BASE = 1699920000000  # 2023-11-14 00:00:00 UTC
    return _BASE + day_offset * _MS_PER_DAY


def _dividend_record(
    instrument_uid: str = "uid-SBER",
    last_buy_offset: int = 0,
    gross_units: int = 5,
    gross_nano: int = 550000000,
    currency: str = "RUB",
    declared_offset: int | None = -20,
    record_offset: int | None = 15,
    payment_offset: int | None = 20,
    dividend_type: str | None = "dividend",
) -> DividendRecord:
    """Build a DividendRecord for testing."""
    _MS_PER_DAY = 86_400_000
    _BASE = 1699920000000

    last_buy_date = _BASE + last_buy_offset * _MS_PER_DAY

    def _to_epoch_ms(offset: int | None) -> int | None:
        if offset is None:
            return None
        return _BASE + offset * _MS_PER_DAY

    return DividendRecord(
        instrument_uid=instrument_uid,
        last_buy_date=last_buy_date,
        gross=Quotation(units=gross_units, nano=gross_nano),
        currency=currency,
        record_date=_to_epoch_ms(record_offset),
        payment_date=_to_epoch_ms(payment_offset),
        declared_date=_to_epoch_ms(declared_offset),
        dividend_type=dividend_type,
    )


# ---------------------------------------------------------------------------
# T-Invest payload parsing
# ---------------------------------------------------------------------------


class TestParseTinvestPayload:
    def test_parses_valid_payload(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": 5.55,
                    "currency": "RUB",
                    "declared_date": "2023-05-25 00:00:00+03:00",
                    "record_date": "2023-07-05 00:00:00+03:00",
                    "payment_date": "2023-07-10 00:00:00+03:00",
                    "dividend_type": "dividend",
                }
            ]
        }
        records = _parse_tinvest_payload(payload)
        assert len(records) == 1
        rec = records[0]
        assert rec.instrument_uid == "uid-SBER"
        assert rec.gross.units == 5
        assert rec.gross.nano == 550000000
        assert rec.currency == "RUB"
        assert rec.dividend_type == "dividend"
        assert rec.declared_date is not None
        assert rec.record_date is not None
        assert rec.payment_date is not None

    def test_parses_multiple_records(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": 5.55,
                    "currency": "RUB",
                    "declared_date": "2023-05-25 00:00:00+03:00",
                },
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-12-15 00:00:00+03:00",
                    "dividend_net": 7.25,
                    "currency": "RUB",
                    "declared_date": "2023-11-20 00:00:00+03:00",
                },
            ]
        }
        records = _parse_tinvest_payload(payload)
        assert len(records) == 2
        assert records[0].last_buy_date < records[1].last_buy_date

    def test_parses_with_zero_nano(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": 5.0,
                    "currency": "RUB",
                    "declared_date": "2023-05-25 00:00:00+03:00",
                }
            ]
        }
        records = _parse_tinvest_payload(payload)
        assert records[0].gross.nano == 0
        assert records[0].gross.units == 5

    def test_parses_with_optional_fields_missing(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": 5.55,
                    "currency": "RUB",
                }
            ]
        }
        records = _parse_tinvest_payload(payload)
        rec = records[0]
        assert rec.record_date is None
        assert rec.payment_date is None
        assert rec.declared_date is None
        assert rec.dividend_type is None

    def test_raises_on_missing_dividends_key(self) -> None:
        with pytest.raises(ValueError, match="missing 'dividends'"):
            _parse_tinvest_payload({"data": []})

    def test_raises_on_missing_last_buy_date(self) -> None:
        payload = {"dividends": [{"instrument_uid": "uid-SBER", "dividend_net": 1.0, "currency": "RUB"}]}
        with pytest.raises(ValueError, match="missing 'last_buy_date'"):
            _parse_tinvest_payload(payload)

    def test_raises_on_missing_dividend_net(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "currency": "RUB",
                }
            ]
        }
        with pytest.raises(ValueError, match="missing 'dividend_net'"):
            _parse_tinvest_payload(payload)

    def test_raises_on_missing_currency(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": 1.0,
                }
            ]
        }
        with pytest.raises(ValueError, match="missing or invalid 'currency'"):
            _parse_tinvest_payload(payload)

    def test_raises_on_negative_dividend_net(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": -1.0,
                    "currency": "RUB",
                }
            ]
        }
        with pytest.raises(ValueError, match="must be non-negative"):
            _parse_tinvest_payload(payload)

    def test_raises_on_empty_dividends_list(self) -> None:
        records = _parse_tinvest_payload({"dividends": []})
        assert records == []

    def test_raises_on_bool_dividend_net(self) -> None:
        payload = {
            "dividends": [
                {
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "dividend_net": True,
                    "currency": "RUB",
                }
            ]
        }
        with pytest.raises(TypeError, match="must not be bool"):
            _parse_tinvest_payload(payload)


# ---------------------------------------------------------------------------
# MOEX ISS dividends payload parsing
# ---------------------------------------------------------------------------


class TestParseMOEXDividends:
    def test_parses_valid_moex_payload(self) -> None:
        payload = {
            "columns": [
                "secid",
                "last_buy_date",
                "gross",
                "currency",
                "record_date",
                "payment_date",
                "declared_date",
                "dividend_type",
            ],
            "data": [
                [
                    "SBER",
                    "2023-06-29 00:00:00",
                    5.55,
                    "RUB",
                    "2023-07-05 00:00:00",
                    "2023-07-10 00:00:00",
                    "2023-05-25 00:00:00",
                    "dividend",
                ]
            ],
        }
        records = _parse_moex_iss_dividends_payload(payload)
        assert len(records) == 1
        rec = records[0]
        assert rec.instrument_uid == "SBER"  # secid used directly (no uid mapping)
        assert rec.gross.units == 5
        assert rec.gross.nano == 550000000
        assert rec.currency == "RUB"

    def test_parses_with_minimal_columns(self) -> None:
        payload = {
            "columns": ["secid", "last_buy_date", "gross", "currency"],
            "data": [["SBER", "2023-06-29 00:00:00", 5.55, "RUB"]],
        }
        records = _parse_moex_iss_dividends_payload(payload)
        rec = records[0]
        assert rec.instrument_uid == "SBER"
        assert rec.record_date is None
        assert rec.payment_date is None
        assert rec.declared_date is None
        assert rec.dividend_type is None

    def test_uses_secid_to_uid_callback(self) -> None:
        payload = {
            "columns": ["secid", "last_buy_date", "gross", "currency"],
            "data": [["SBER", "2023-06-29 00:00:00", 5.55, "RUB"]],
        }

        def secid_to_uid(secid: str) -> str:
            return f"uid-{secid}"

        records = _parse_moex_iss_dividends_payload(payload, secid_to_uid=secid_to_uid)
        assert records[0].instrument_uid == "uid-SBER"

    def test_raises_on_missing_columns(self) -> None:
        payload = {
            "columns": ["secid", "last_buy_date"],
            "data": [["SBER", "2023-06-29 00:00:00"]],
        }
        with pytest.raises(ValueError, match="missing columns"):
            _parse_moex_iss_dividends_payload(payload)

    def test_raises_on_short_row(self) -> None:
        payload = {
            "columns": ["secid", "last_buy_date", "gross", "currency"],
            "data": [["SBER", "2023-06-29 00:00:00"]],
        }
        with pytest.raises(ValueError, match="row length"):
            _parse_moex_iss_dividends_payload(payload)

    def test_raises_on_empty_columns(self) -> None:
        with pytest.raises(ValueError, match="missing or empty 'columns'"):
            _parse_moex_iss_dividends_payload({"columns": [], "data": []})


# ---------------------------------------------------------------------------
# loads_dividends (JSON string → records)
# ---------------------------------------------------------------------------


class TestLoadsDividends:
    def test_parses_tinvest_json_string(self) -> None:
        payload = json.dumps(
            {
                "dividends": [
                    {
                        "instrument_uid": "uid-SBER",
                        "last_buy_date": "2023-06-29 00:00:00+03:00",
                        "dividend_net": 5.55,
                        "currency": "RUB",
                    }
                ]
            }
        )
        records = loads_dividends(payload)
        assert len(records) == 1
        assert records[0].instrument_uid == "uid-SBER"

    def test_parses_moex_json_string(self) -> None:
        payload = json.dumps(
            {
                "columns": ["secid", "last_buy_date", "gross", "currency"],
                "data": [["SBER", "2023-06-29 00:00:00", 5.55, "RUB"]],
            }
        )
        records = loads_dividends(payload)
        assert len(records) == 1
        assert records[0].instrument_uid == "SBER"

    def test_raises_on_unknown_shape(self) -> None:
        with pytest.raises(ValueError, match="T-Invest|MOEX ISS"):
            loads_dividends('{"foo": "bar"}')

    def test_raises_on_non_string(self) -> None:
        with pytest.raises(TypeError, match="must be a JSON string"):
            loads_dividends({"dividends": []})


# ---------------------------------------------------------------------------
# DividendRecord dataclass
# ---------------------------------------------------------------------------


class TestDividendRecord:
    def test_is_frozen(self) -> None:
        rec = DividendRecord(
            instrument_uid="uid-SBER",
            last_buy_date=1699920000000,
            gross=Quotation(units=5, nano=550000000),
            currency="RUB",
        )
        with pytest.raises(AttributeError):  # dataclass frozen
            rec.instrument_uid = "uid-OTHER"


# ---------------------------------------------------------------------------
# Batch ingest
# ---------------------------------------------------------------------------


class TestIngestDividends:
    def test_basic_ingest(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2), _ts(10), _ts(15), _ts(20))
        dividends = [_dividend_record(last_buy_offset=0)]
        as_of = _now_ms()

        result = ingest_dividends(
            conn,
            "uid-SBER",
            dividends,
            as_of,
            calendar,
            source="tinvest",
        )
        conn.commit()

        assert result.stored == 1
        assert result.source_version == 1
        assert result.instrument_uid == "uid-SBER"

        # Verify stored in DB.
        rows = conn.execute("SELECT * FROM dividends").fetchall()
        assert len(rows) == 1

    def test_ex_date_derived_from_calendar(self) -> None:
        """When ex_date is None, it should be derived as last_buy_date + 1 trading day."""
        conn = _bootstrap_db()
        # Calendar: days 0, 1, 2, 5, 10, 15, 20
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2), _ts(5), _ts(10), _ts(15), _ts(20))
        dividends = [_dividend_record(last_buy_offset=0, record_offset=None, payment_offset=None, declared_offset=None)]
        as_of = _now_ms()

        _result = ingest_dividends(
            conn,
            "uid-SBER",
            dividends,
            as_of,
            calendar,
            source="tinvest",
        )
        conn.commit()

        # ex_date should be day 1 (next trading day after day 0).
        row = conn.execute("SELECT ex_date FROM dividends").fetchone()
        assert row is not None
        assert row[0] == _ts(1)

    def test_version_increments_on_second_ingest(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        dividends1 = [_dividend_record(last_buy_offset=0)]
        as_of = _now_ms()

        result1 = ingest_dividends(
            conn, "uid-SBER", dividends1, as_of, calendar, source="tinvest"
        )
        conn.commit()

        dividends2 = [_dividend_record(last_buy_offset=1)]
        result2 = ingest_dividends(
            conn, "uid-SBER", dividends2, as_of, calendar, source="tinvest"
        )
        conn.commit()

        assert result1.source_version == 1
        assert result2.source_version == 2

    def test_raises_on_empty_batch(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        with pytest.raises(ValueError, match="zero dividends"):
            ingest_dividends(
                conn,
                "uid-SBER",
                [],
                _now_ms(),
                calendar,
                source="tinvest",
            )

    def test_raises_on_inconsistent_uid(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        dividends = [
            _dividend_record(instrument_uid="uid-SBER", last_buy_offset=0),
            _dividend_record(instrument_uid="uid-TCSG", last_buy_offset=1),
        ]
        with pytest.raises(ValueError, match="inconsistent instrument_uid"):
            ingest_dividends(
                conn,
                "uid-SBER",
                dividends,
                _now_ms(),
                calendar,
                source="tinvest",
            )

    def test_secid_to_uid_renames_secid(self) -> None:
        """Records that carry a secid (not uid-) should be renamed."""
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        rec = DividendRecord(
            instrument_uid="SBER",  # secid, not uid-
            last_buy_date=_ts(0),
            gross=Quotation(units=5, nano=550000000),
            currency="RUB",
        )
        as_of = _now_ms()

        def secid_to_uid(secid: str) -> str:
            return f"uid-{secid}"

        result = ingest_dividends(
            conn,
            "uid-SBER",
            [rec],
            as_of,
            calendar,
            source="moex_iss",
            secid_to_uid=secid_to_uid,
        )
        conn.commit()

        assert result.stored == 1
        row = conn.execute(
            "SELECT source_version FROM dividends WHERE instrument_uid = ?",
            ("uid-SBER",),
        ).fetchone()
        assert row is not None

    def test_duplicate_detection_across_versions(self) -> None:
        """Same last_buy_date in different source_version should be stored."""
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        dividends = [_dividend_record(last_buy_offset=0)]
        as_of = _now_ms()

        # First ingest.
        result1 = ingest_dividends(
            conn, "uid-SBER", dividends, as_of, calendar, source="tinvest"
        )
        conn.commit()

        # Second ingest with same last_buy_date (different source).
        result2 = ingest_dividends(
            conn,
            "uid-SBER",
            dividends,
            as_of,
            calendar,
            source="moex_iss",
        )
        conn.commit()

        assert result1.stored == 1
        assert result2.stored == 1

    def test_invalid_source_version(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        with pytest.raises(TypeError, match="as_of must be an int"):
            ingest_dividends(
                conn,
                "uid-SBER",
                [_dividend_record(last_buy_offset=0)],
                "not_an_int",  # type: ignore
                calendar,
                source="tinvest",
            )

    def test_invalid_source_string(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        with pytest.raises(ValueError, match="source must be a non-empty string"):
            ingest_dividends(
                conn,
                "uid-SBER",
                [_dividend_record(last_buy_offset=0)],
                _now_ms(),
                calendar,
                source="",
            )


# ---------------------------------------------------------------------------
# _dividend_amount_to_quotation
# ---------------------------------------------------------------------------


class TestDividendAmountToQuotation:
    def test_whole_number(self) -> None:
        q = _dividend_amount_to_quotation(5.0, field="test")
        assert q.units == 5
        assert q.nano == 0

    def test_with_nano(self) -> None:
        q = _dividend_amount_to_quotation(5.55, field="test")
        assert q.units == 5
        assert q.nano == 550000000

    def test_from_string(self) -> None:
        q = _dividend_amount_to_quotation("5.55", field="test")
        assert q.units == 5
        assert q.nano == 550000000

    def test_raises_on_negative(self) -> None:
        with pytest.raises(ValueError, match="must be non-negative"):
            _dividend_amount_to_quotation(-1.0, field="test")

    def test_raises_on_zero(self) -> None:
        with pytest.raises(ValueError, match="must be positive"):
            _dividend_amount_to_quotation(0, field="test")

    def test_raises_on_bool(self) -> None:
        with pytest.raises(TypeError, match="must not be bool"):
            _dividend_amount_to_quotation(True, field="test")


# ---------------------------------------------------------------------------
# Read path: read_dividends_known_as_of
# ---------------------------------------------------------------------------


class TestReadDividendsKnownAsOf:
    def test_reads_stored_dividends(self) -> None:
        conn = _bootstrap_db()
        calendar = _make_calendar(_ts(0), _ts(1), _ts(2))
        dividends = [_dividend_record(last_buy_offset=0)]
        as_of = _now_ms()

        ingest_dividends(
            conn, "uid-SBER", dividends, as_of, calendar, source="tinvest"
        )
        conn.commit()

        # decision_ts after as_of → visible.
        result = read_dividends_known_as_of(
            conn,
            instrument_uid="uid-SBER",
            decision_ts=as_of + 1_000_000,
        )
        assert len(result) == 1
        assert result[0].last_buy_date == _ts(0)
        assert result[0].source == "tinvest"

    def test_excludes_unknown_instrument(self) -> None:
        conn = _bootstrap_db()
        result = read_dividends_known_as_of(
            conn,
            instrument_uid="uid-UNKNOWN",
            decision_ts=_now_ms() + 1_000_000,
        )
        assert result == []
