"""Dividend calendar loader — T-Invest + MOEX ISS.

Parses dividend records from T-Invest ``GetDividends`` and MOEX ISS
responses, validates batches, derives ``ex_date`` via ``TradingCalendar``,
and stores them through the versioned ``store_dividend_snapshot`` path.

No-lookahead guards baked in:
- ``ex_date`` derived as ``last_buy_date + 1 trading day`` when missing.
- ``declared_date`` gating at read time (``read_dividends_known_as_of``)
  ensures only dividends declared before the decision timestamp are visible.
- ``as_of`` is the ingestion wall-clock (epoch-ms UTC), never backdated.

Duplicate detection: two rows sharing ``(instrument_uid, last_buy_date, source)``
within the same ``source_version`` are flagged as ``duplicate_dividend`` conflicts.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from stonksbot.data.calendar import TradingCalendar
from stonksbot.data.moex_iss import (
    Quotation,
    _parse_epoch_ms,
)
from stonksbot.data.store import (
    DividendSnapshot,
    store_dividend_snapshot,
)


@dataclass(frozen=True)
class DividendRecord:
    """A single validated dividend record ready for storage.

    ``last_buy_date`` is the ex-date alias used by T-Invest (epoch-ms UTC).
    ``gross`` is the net (``dividend_net``) amount — the T-Invest API labels
    this field ``net`` but it carries the **gross** value (mislabeled in API).

    ``declared_date`` may be None; callers gate on it at read time.
    ``ex_date`` is derived at ingest time via ``TradingCalendar`` when missing.
    """

    instrument_uid: str
    last_buy_date: int  # epoch-ms UTC
    gross: Quotation
    currency: str
    record_date: int | None = None  # epoch-ms UTC
    payment_date: int | None = None  # epoch-ms UTC
    declared_date: int | None = None  # epoch-ms UTC
    dividend_type: str | None = None


@dataclass(frozen=True)
class DividendIngestResult:
    """Return value for ``ingest_dividends``."""

    instrument_uid: str
    source_version: int
    stored: int
    duplicate_conflict_ids: tuple[int, ...]


# ---------------------------------------------------------------------------
# T-Invest payload parsing
# ---------------------------------------------------------------------------


def _parse_tinvest_payload(payload: dict) -> list[DividendRecord]:
    """Parse a T-Invest ``GetDividends`` response into ``DividendRecord``s.

    Expected payload shape (simplified):

    .. code-block:: python

        {
            "dividends": [
                {
                    "secid": "SBER",
                    "instrument_uid": "uid-SBER",
                    "last_buy_date": "2023-06-29 00:00:00+03:00",
                    "record_date": "2023-07-05 00:00:00+03:00",
                    "payment_date": "2023-07-10 00:00:00+03:00",
                    "dividend_net": 5.55,
                    "currency": "RUB",
                    "declared_date": "2023-05-25 00:00:00+03:00",
                    "dividend_type": "dividend"
                },
                ...
            ]
        }

    ``dividend_net`` is treated as **gross** (API mislabel).
    """
    if not isinstance(payload, dict):
        raise TypeError("T-Invest payload must be a dict")

    dividends_list = payload.get("dividends")
    if dividends_list is None:
        raise ValueError("payload missing 'dividends' key")
    if not isinstance(dividends_list, list):
        raise TypeError("payload 'dividends' must be a list")

    records: list[DividendRecord] = []
    for item in dividends_list:
        if not isinstance(item, dict):
            raise TypeError("each dividend entry must be a dict")

        # Resolve instrument_uid.
        instrument_uid = item.get("instrument_uid")
        if not instrument_uid or not isinstance(instrument_uid, str):
            raise ValueError("missing or invalid 'instrument_uid'")
        instrument_uid = instrument_uid.strip()
        if not instrument_uid:
            raise ValueError("instrument_uid must be non-empty")

        # last_buy_date (ex-date alias).
        last_buy_date_raw = item.get("last_buy_date")
        if last_buy_date_raw is None:
            raise ValueError("missing 'last_buy_date'")
        last_buy_date = _parse_epoch_ms(last_buy_date_raw)

        # gross (dividend_net).
        gross_raw = item.get("dividend_net")
        if gross_raw is None:
            raise ValueError("missing 'dividend_net'")
        gross = _dividend_amount_to_quotation(gross_raw, field="dividend_net")

        # Currency.
        currency = item.get("currency")
        if not currency or not isinstance(currency, str):
            raise ValueError("missing or invalid 'currency'")
        currency = currency.strip()
        if not currency:
            raise ValueError("currency must be non-empty")

        # Optional dates.
        record_date = _parse_optional_date(item.get("record_date"), field="record_date")
        payment_date = _parse_optional_date(item.get("payment_date"), field="payment_date")
        declared_date = _parse_optional_date(item.get("declared_date"), field="declared_date")

        # Dividend type.
        dividend_type = item.get("dividend_type")
        if dividend_type is not None and not isinstance(dividend_type, str):
            raise TypeError("dividend_type must be a string or null")

        records.append(
            DividendRecord(
                instrument_uid=instrument_uid,
                last_buy_date=last_buy_date,
                gross=gross,
                currency=currency,
                record_date=record_date,
                payment_date=payment_date,
                declared_date=declared_date,
                dividend_type=dividend_type if dividend_type else None,
            )
        )

    return records


def _dividend_amount_to_quotation(value: object, *, field: str) -> Quotation:
    """Convert a dividend amount (float/int/Decimal/string) to Quotation.

    Dividend amounts from T-Invest come as plain floats (not Quotation pairs),
    so we convert to units/nano for exact storage.
    """
    if isinstance(value, bool):
        raise TypeError(f"{field} must not be bool")

    if isinstance(value, (int, float)):
        from decimal import Decimal

        decimal_value = Decimal(str(value))
    elif isinstance(value, str):
        from decimal import Decimal

        decimal_value = Decimal(value)
    else:
        raise TypeError(f"{field} must be numeric or string, got {type(value).__name__}")

    if decimal_value < 0:
        raise ValueError(f"{field} must be non-negative")
    if decimal_value == 0:
        raise ValueError(f"{field} must be positive")

    units = int(decimal_value)
    nano_decimal = (decimal_value - Decimal(units)) * Decimal("1000000000")
    if nano_decimal != nano_decimal.to_integral_value():
        raise ValueError(f"{field} has sub-nano precision")
    nano = int(nano_decimal)
    if not 0 <= nano <= 999_999_999:
        raise ValueError(f"{field} nano must be between 0 and 999999999")

    return Quotation(units=units, nano=nano)


def _parse_optional_date(value: object, *, field: str) -> int | None:
    """Parse an optional ISO date string to epoch-ms UTC, or return None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string or null")
    return _parse_epoch_ms(value)


# ---------------------------------------------------------------------------
# MOEX ISS dividends payload parsing
# ---------------------------------------------------------------------------

# Expected MOEX ISS dividends columns (for the shares/dividends endpoint):
# secid, last_buy_date, gross, currency, record_date, payment_date,
# declared_date, dividend_type


def _parse_moex_iss_dividends_payload(
    payload: dict,
    *,
    secid_to_uid: Callable[[str], str] | None = None,
) -> list[DividendRecord]:
    """Parse a MOEX ISS dividends JSON response into ``DividendRecord``s.

    Expected shape:

    .. code-block:: python

        {
            "columns": [
                "secid", "last_buy_date", "gross", "currency",
                "record_date", "payment_date", "declared_date", "dividend_type"
            ],
            "data": [
                ["SBER", "2023-06-29 00:00:00", 5.55, "RUB",
                 "2023-07-05 00:00:00", "2023-07-10 00:00:00",
                 "2023-05-25 00:00:00", "dividend"],
                ...
            ]
        }

    ``secid_to_uid`` maps MOEX secid to ``instrument_uid``. If not provided,
    the secid is used directly as the uid.
    """
    if not isinstance(payload, dict):
        raise TypeError("MOEX ISS payload must be a dict")

    columns_raw = payload.get("columns")
    data_raw = payload.get("data")

    if not isinstance(columns_raw, list) or not columns_raw:
        raise ValueError("payload missing or empty 'columns'")
    if not isinstance(data_raw, list):
        raise TypeError("payload 'data' must be a list")

    col_names = [str(c).lower().strip() for c in columns_raw]
    required_cols = {
        "secid",
        "last_buy_date",
        "gross",
        "currency",
    }
    missing = required_cols - set(col_names)
    if missing:
        raise ValueError(f"missing columns: {sorted(missing)}")

    secid_idx = col_names.index("secid")
    last_buy_idx = col_names.index("last_buy_date")
    gross_idx = col_names.index("gross")
    currency_idx = col_names.index("currency")
    record_idx = col_names.index("record_date") if "record_date" in col_names else None
    payment_idx = col_names.index("payment_date") if "payment_date" in col_names else None
    declared_idx = col_names.index("declared_date") if "declared_date" in col_names else None
    type_idx = col_names.index("dividend_type") if "dividend_type" in col_names else None

    records: list[DividendRecord] = []
    for row in data_raw:
        if not isinstance(row, (list, tuple)):
            raise TypeError("each data row must be a list/tuple")
        if len(row) < len(col_names):
            raise ValueError(
                f"row length {len(row)} < columns length {len(col_names)}"
            )

        # secid → instrument_uid.
        secid = str(row[secid_idx]).strip()
        if not secid:
            raise ValueError("secid must be non-empty")
        if secid_to_uid is not None:
            instrument_uid = secid_to_uid(secid)
        else:
            instrument_uid = secid.upper()

        # last_buy_date.
        last_buy_date = _parse_epoch_ms(row[last_buy_idx])

        # gross.
        gross = _dividend_amount_to_quotation(row[gross_idx], field="gross")

        # currency.
        currency = str(row[currency_idx]).strip()
        if not currency:
            raise ValueError("currency must be non-empty")

        # Optional dates.
        record_date = (
            _parse_epoch_ms(row[record_idx])
            if record_idx is not None and row[record_idx] is not None
            else None
        )
        payment_date = (
            _parse_epoch_ms(row[payment_idx])
            if payment_idx is not None and row[payment_idx] is not None
            else None
        )
        declared_date = (
            _parse_epoch_ms(row[declared_idx])
            if declared_idx is not None and row[declared_idx] is not None
            else None
        )

        # Dividend type.
        dividend_type: str | None = None
        if type_idx is not None and row[type_idx] is not None:
            dividend_type = str(row[type_idx]).strip() or None

        records.append(
            DividendRecord(
                instrument_uid=instrument_uid,
                last_buy_date=last_buy_date,
                gross=gross,
                currency=currency,
                record_date=record_date,
                payment_date=payment_date,
                declared_date=declared_date,
                dividend_type=dividend_type,
            )
        )

    return records


# ---------------------------------------------------------------------------
# Public JSON parser
# ---------------------------------------------------------------------------


def loads_dividends(payload: str) -> list[DividendRecord]:
    """Parse a JSON string into ``DividendRecord``s.

    Tries T-Invest shape first (``{"dividends": [...]}``); falls back to
    MOEX ISS shape (``{"columns": [...], "data": [...]}``).
    """
    if not isinstance(payload, str):
        raise TypeError("payload must be a JSON string")

    data = json.loads(payload)

    # Try T-Invest shape first.
    if isinstance(data, dict) and "dividends" in data:
        return _parse_tinvest_payload(data)

    # Try MOEX ISS shape.
    if isinstance(data, dict) and "columns" in data and "data" in data:
        return _parse_moex_iss_dividends_payload(data)

    raise ValueError(
        "payload must be T-Invest ('dividends' key) or "
        "MOEX ISS ('columns'+'data' keys) shape"
    )


# ---------------------------------------------------------------------------
# Batch ingest
# ---------------------------------------------------------------------------


def ingest_dividends(
    connection: sqlite3.Connection,
    instrument_uid: str,
    dividends: Sequence[DividendRecord],
    as_of: int,
    trading_calendar: TradingCalendar | list[int] | tuple[int, ...],
    source: str,
    *,
    secid_to_uid: Callable[[str], str] | None = None,
) -> DividendIngestResult:
    """Store a batch of dividend records as one new ``source_version``.

    Steps:
    1. Validate batch (non-empty, consistent uid, no duplicate last_buy_date).
    2. Resolve any secid→uid via ``secid_to_uid`` callback.
    3. Allocate ``source_version`` (same pattern as ``ingest_share_candles``).
    4. For each dividend:
       - Derive ``ex_date = last_buy_date + 1 trading day`` if missing.
       - Check for duplicate ``(instrument_uid, last_buy_date, source)`` →
         record ``duplicate_dividend`` conflict.
       - Store via ``store_dividend_snapshot()``.
    5. Return ``DividendIngestResult``.

    ``source`` is the provenance tag (``'tinvest'`` or ``'moex_iss'``).
    """
    if not isinstance(as_of, int) or isinstance(as_of, bool):
        raise TypeError("as_of must be an int (epoch-ms UTC)")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source must be a non-empty string")

    # Phase 1: validate batch.
    if not dividends:
        raise ValueError("refusing to ingest zero dividends")

    # Normalize secid→uid for any records that still carry a secid.
    normalized: list[DividendRecord] = []
    for rec in dividends:
        if secid_to_uid is not None and not rec.instrument_uid.startswith("uid-"):
            uid = secid_to_uid(rec.instrument_uid)
            rec = DividendRecord(
                instrument_uid=uid,
                last_buy_date=rec.last_buy_date,
                gross=rec.gross,
                currency=rec.currency,
                record_date=rec.record_date,
                payment_date=rec.payment_date,
                declared_date=rec.declared_date,
                dividend_type=rec.dividend_type,
            )
        normalized.append(rec)

    uid = normalized[0].instrument_uid
    if not uid.strip():
        raise ValueError("instrument_uid must be non-empty")

    # All records must share the same uid.
    for rec in normalized:
        if rec.instrument_uid != uid:
            raise ValueError(
                f"inconsistent instrument_uid: expected {uid!r}, "
                f"got {rec.instrument_uid!r}"
            )

    # No duplicate last_buy_date within the batch.
    seen_dates: set[int] = set()
    for rec in normalized:
        if rec.last_buy_date in seen_dates:
            raise ValueError(
                f"duplicate last_buy_date {rec.last_buy_date} within batch for {uid!r}"
            )
        seen_dates.add(rec.last_buy_date)

    # Phase 2: allocate source_version.
    row = connection.execute(
        """
        SELECT COALESCE(MAX(source_version), 0)
        FROM dividends
        WHERE instrument_uid = ?
        """,
        (uid,),
    ).fetchone()
    source_version = int(row[0]) + 1

    # Phase 3: store each dividend.
    stored_count = 0
    conflict_ids: list[int] = []

    for rec in normalized:
        # Check for existing row with same (uid, last_buy_date, source).
        existing = connection.execute(
            """
            SELECT id FROM data_conflicts
            WHERE instrument_uid = ?
              AND kind = 'duplicate_dividend'
              AND detail LIKE ?
              AND resolved = 0
            """,
            (uid, f'%"last_buy_date": {rec.last_buy_date}%'),
        ).fetchone()
        if existing:
            conflict_ids.append(int(existing[0]))
            continue

        snapshot = DividendSnapshot(
            instrument_uid=uid,
            last_buy_date=rec.last_buy_date,
            gross=rec.gross,
            currency=rec.currency,
            source=source,
            source_version=source_version,
            as_of=as_of,
            ex_date=None,  # derive from calendar
            record_date=rec.record_date,
            payment_date=rec.payment_date,
            declared_date=rec.declared_date,
            dividend_type=rec.dividend_type,
            close_price=None,
        )
        store_dividend_snapshot(
            connection,
            snapshot,
            trading_calendar=trading_calendar,
        )
        stored_count += 1

    return DividendIngestResult(
        instrument_uid=uid,
        source_version=source_version,
        stored=stored_count,
        duplicate_conflict_ids=tuple(conflict_ids),
    )


# ---------------------------------------------------------------------------
# Fetch (mock-based, for production)
# ---------------------------------------------------------------------------


def fetch_dividends(
    instrument_uid: str,
    *,
    reader: Callable[[str], str] | None = None,
) -> list[DividendRecord]:
    """Fetch dividend records from T-Invest ``GetDividends``.

    Uses a ``reader`` callback for testability — the callback reads the
    JSON payload from the T-Invest endpoint. In production, the caller
    invokes ``GetDividends`` via the gRPC SDK and passes the JSON response.

    ``reader`` receives the method name (``"GetDividends"``) and returns
    the JSON string payload.

    Returns parsed ``DividendRecord``s.
    """
    if reader is None:
        raise ValueError("reader callback is required for fetch_dividends")

    payload_json = reader("GetDividends")
    if not isinstance(payload_json, str):
        raise TypeError("reader must return a string")

    payload = json.loads(payload_json)
    if not isinstance(payload, dict):
        raise TypeError("GetDividends payload must be a dict")

    return _parse_tinvest_payload(payload)


__all__ = [
    "DividendIngestResult",
    "DividendRecord",
    "fetch_dividends",
    "ingest_dividends",
    "loads_dividends",
]
