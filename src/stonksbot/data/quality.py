from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from stonksbot.data.moex_iss import Quotation
from stonksbot.data.store import (
    CandleSnapshot,
    ConflictKind,
    mark_stale,
    record_persistent_data_conflict,
)

_NANOS_PER_UNIT = 1_000_000_000


@dataclass(frozen=True)
class DetectedDataConflict:
    conflict_id: int
    signal_id: int
    instrument_uid: str
    ts: int
    kind: ConflictKind


def detect_close_divergences(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    decision_ts: int,
    as_of: int,
    threshold_pct: Decimal,
    interval: Literal["1day"] = "1day",
) -> tuple[DetectedDataConflict, ...]:
    """Record persistent close divergence between MOEX ISS and T-Invest D1 closes.

    Reads only candle versions known by ``decision_ts``. The denominator is the
    MOEX ISS close, matching the contract's "T-Invest vs ISS" cross-check.
    """
    if threshold_pct < 0:
        raise ValueError("threshold_pct must be non-negative")

    by_ts_source: dict[tuple[int, str], Quotation] = {}
    rows = connection.execute(
        """
        WITH latest AS (
          SELECT instrument_uid, interval, ts, source, MAX(source_version) AS source_version
          FROM candles
          WHERE instrument_uid = ?
            AND interval = ?
            AND ts <= ?
            AND as_of <= ?
            AND source IN ('moex_iss', 'tinvest')
          GROUP BY instrument_uid, interval, ts, source
        )
        SELECT c.ts, c.source, c.close_units, c.close_nano
        FROM candles c
        JOIN latest l
          ON l.instrument_uid = c.instrument_uid
         AND l.interval = c.interval
         AND l.ts = c.ts
         AND l.source = c.source
         AND l.source_version = c.source_version
        ORDER BY c.ts
        """,
        (instrument_uid, interval, decision_ts, decision_ts),
    ).fetchall()
    for ts, source, close_units, close_nano in rows:
        by_ts_source[(int(ts), str(source))] = Quotation(int(close_units), int(close_nano))

    detected: list[DetectedDataConflict] = []
    for ts in sorted({key[0] for key in by_ts_source}):
        iss = by_ts_source.get((ts, "moex_iss"))
        tinvest = by_ts_source.get((ts, "tinvest"))
        if iss is None or tinvest is None:
            continue
        iss_nanos = _quotation_to_nanos(iss)
        tinvest_nanos = _quotation_to_nanos(tinvest)
        pct = (Decimal(abs(tinvest_nanos - iss_nanos)) / Decimal(iss_nanos)) * Decimal(100)
        if pct <= threshold_pct:
            continue
        conflict_id, signal_id = record_persistent_data_conflict(
            connection,
            instrument_uid=instrument_uid,
            ts=ts,
            kind="close_divergence",
            detail={
                "moex_iss_close_nano": iss_nanos,
                "tinvest_close_nano": tinvest_nanos,
                "divergence_pct": str(pct),
                "threshold_pct": str(threshold_pct),
            },
            as_of=as_of,
        )
        detected.append(
            DetectedDataConflict(
                conflict_id=conflict_id,
                signal_id=signal_id,
                instrument_uid=instrument_uid,
                ts=ts,
                kind="close_divergence",
            )
        )
    return tuple(detected)


def detect_duplicate_bar_timestamps(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    candles: list[CandleSnapshot] | tuple[CandleSnapshot, ...],
    as_of: int,
) -> tuple[DetectedDataConflict, ...]:
    """Record duplicate D1 bar labels from one fetched batch without storing them."""
    seen: set[tuple[str, int, int]] = set()
    duplicate_ts: set[int] = set()
    for candle in candles:
        if candle.instrument_uid != instrument_uid:
            raise ValueError("all candles must match instrument_uid")
        key = (candle.interval, candle.source_version, candle.ts)
        if key in seen:
            duplicate_ts.add(candle.ts)
        seen.add(key)

    detected: list[DetectedDataConflict] = []
    for ts in sorted(duplicate_ts):
        conflict_id, signal_id = record_persistent_data_conflict(
            connection,
            instrument_uid=instrument_uid,
            ts=ts,
            kind="duplicate_bar",
            detail={"detector": "duplicate_bar_timestamps"},
            as_of=as_of,
        )
        detected.append(
            DetectedDataConflict(
                conflict_id=conflict_id,
                signal_id=signal_id,
                instrument_uid=instrument_uid,
                ts=ts,
                kind="duplicate_bar",
            )
        )
    return tuple(detected)


def mark_stale_latest_candle(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    expected_latest_ts: int,
    decision_ts: int,
    interval: Literal["1day"] = "1day",
) -> bool:
    """Mark the latest known bar stale when it is older than the expected finalized session."""
    latest_ts_cutoff = min(decision_ts, expected_latest_ts)
    row = connection.execute(
        """
        WITH latest AS (
          SELECT instrument_uid, interval, ts, MAX(source_version) AS source_version
          FROM candles
          WHERE instrument_uid = ?
            AND interval = ?
            AND ts <= ?
            AND as_of <= ?
          GROUP BY instrument_uid, interval, ts
          ORDER BY ts DESC
          LIMIT 1
        )
        SELECT ts, source_version
        FROM latest
        """,
        (instrument_uid, interval, latest_ts_cutoff, decision_ts),
    ).fetchone()
    if row is None:
        return False
    ts = int(row[0])
    if ts >= expected_latest_ts:
        return False
    mark_stale(
        connection,
        instrument_uid=instrument_uid,
        interval=interval,
        ts=ts,
        source_version=int(row[1]),
    )
    return True


def update_instrument_liquidity_stats(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    avg_turnover_rub: int,
    spread_bps: int,
    as_of: int,
) -> None:
    """Update canonical reference liquidity stats consumed by eligibility."""
    _validate_non_negative_int(avg_turnover_rub, name="avg_turnover_rub")
    _validate_non_negative_int(spread_bps, name="spread_bps")
    cursor = connection.execute(
        """
        UPDATE instrument_reference
        SET avg_turnover_rub = ?,
            spread_bps = ?,
            source_version = source_version + 1,
            as_of = ?
        WHERE instrument_uid = ?
        """,
        (avg_turnover_rub, spread_bps, as_of, instrument_uid),
    )
    if cursor.rowcount != 1:
        raise ValueError(f"unknown instrument_uid: {instrument_uid}")


def _quotation_to_nanos(value: Quotation) -> int:
    return value.units * _NANOS_PER_UNIT + value.nano


def _validate_non_negative_int(value: int, *, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")


__all__ = [
    "DetectedDataConflict",
    "detect_close_divergences",
    "detect_duplicate_bar_timestamps",
    "mark_stale_latest_candle",
    "update_instrument_liquidity_stats",
]
