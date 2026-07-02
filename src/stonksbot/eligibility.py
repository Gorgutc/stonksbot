from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal, cast

from stonksbot.config import EligibilitySettings, RiskSettings
from stonksbot.data.moex_iss import Quotation
from stonksbot.data.store import read_latest_candles

_NANOS_PER_RUB = 1_000_000_000

SkipReason = Literal[
    "lot_too_expensive",
    "low_liquidity",
    "wide_spread",
    "not_trading",
    "data_missing",
    "data_conflict",
]


@dataclass(frozen=True)
class EligibleInstrument:
    instrument_uid: str
    ticker: str


@dataclass(frozen=True)
class SkippedInstrument:
    instrument_uid: str
    ticker: str
    reason: SkipReason
    signal_id: int


@dataclass(frozen=True)
class EligibilityResult:
    eligible: tuple[EligibleInstrument, ...]
    skipped: tuple[SkippedInstrument, ...]


def run_eligibility_filter(
    connection: sqlite3.Connection,
    *,
    decision_ts: int,
    created_at: int,
    eligibility: EligibilitySettings,
    risk: RiskSettings,
    required_lookback: int,
) -> EligibilityResult:
    """Evaluate the per-cycle entry eligibility filter for approved shares only."""
    if required_lookback <= 0:
        raise ValueError("required_lookback must be positive")

    eligible_items: list[EligibleInstrument] = []
    skipped_items: list[SkippedInstrument] = []
    rows = connection.execute(
        """
        SELECT
          instrument_uid, ticker, is_tradable, lot,
          avg_turnover_rub, spread_bps, data_status
        FROM instrument_reference
        WHERE instrument_kind = 'share'
          AND whitelist_status = 'approved'
        ORDER BY ticker
        """
    ).fetchall()
    for row in rows:
        instrument_uid = str(row[0])
        ticker = str(row[1])
        reason = _evaluate_one(
            connection,
            instrument_uid=instrument_uid,
            decision_ts=decision_ts,
            is_tradable=bool(row[2]),
            lot=_optional_int(row[3]),
            avg_turnover_rub=_optional_int(row[4]),
            spread_bps=_optional_int(row[5]),
            data_status=str(row[6]),
            eligibility=eligibility,
            risk=risk,
            required_lookback=required_lookback,
        )
        if reason is None:
            eligible_items.append(EligibleInstrument(instrument_uid=instrument_uid, ticker=ticker))
            continue
        signal_id, stored_reason = _record_skipped_signal(
            connection,
            instrument_uid=instrument_uid,
            decision_ts=decision_ts,
            reason=reason,
            created_at=created_at,
        )
        skipped_items.append(
            SkippedInstrument(
                instrument_uid=instrument_uid,
                ticker=ticker,
                reason=stored_reason,
                signal_id=signal_id,
            )
        )
    return EligibilityResult(eligible=tuple(eligible_items), skipped=tuple(skipped_items))


def _evaluate_one(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    decision_ts: int,
    is_tradable: bool,
    lot: int | None,
    avg_turnover_rub: int | None,
    spread_bps: int | None,
    data_status: str,
    eligibility: EligibilitySettings,
    risk: RiskSettings,
    required_lookback: int,
) -> SkipReason | None:
    if data_status == "data_conflict":
        return "data_conflict"
    if data_status != "ok":
        return "data_missing"
    if not is_tradable:
        return "not_trading"

    candles = read_latest_candles(
        connection,
        instrument_uid=instrument_uid,
        decision_ts=decision_ts,
        entry_safe=True,
        limit=required_lookback,
    )
    if len(candles) < required_lookback:
        return "data_missing"
    if sum(1 for candle in candles if candle.volume > 0) < eligibility.min_trading_days:
        return "low_liquidity"
    if avg_turnover_rub is None:
        return "data_missing"
    if avg_turnover_rub < eligibility.min_turnover_rub:
        return "low_liquidity"
    if spread_bps is None:
        return "data_missing"
    if spread_bps > eligibility.max_spread_bps:
        return "wide_spread"
    if lot is None or lot <= 0:
        return "data_missing"

    reference_price = candles[-1].close
    lot_value_nanos = lot * _quotation_to_nanos(reference_price)
    max_value_nanos = risk.capital_rub * _NANOS_PER_RUB * eligibility.max_lot_value_pct
    if lot_value_nanos * 100 > max_value_nanos:
        return "lot_too_expensive"
    return None


def _record_skipped_signal(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    decision_ts: int,
    reason: SkipReason,
    created_at: int,
) -> tuple[int, SkipReason]:
    connection.execute(
        """
        INSERT INTO signals (instrument_uid, ts, decision, reason, created_at)
        SELECT ?, ?, 'skipped', ?, ?
        WHERE NOT EXISTS (
          SELECT 1
          FROM signals
          WHERE instrument_uid = ?
            AND ts = ?
            AND decision = 'skipped'
        )
        """,
        (instrument_uid, decision_ts, reason, created_at, instrument_uid, decision_ts),
    )
    row = connection.execute(
        """
        SELECT id, reason
        FROM signals
        WHERE instrument_uid = ?
          AND ts = ?
          AND decision = 'skipped'
        ORDER BY id
        LIMIT 1
        """,
        (instrument_uid, decision_ts),
    ).fetchone()
    if row is None:
        raise RuntimeError("failed to record skipped eligibility signal")
    return int(row[0]), cast(SkipReason, str(row[1]))


def _quotation_to_nanos(value: Quotation) -> int:
    return value.units * _NANOS_PER_RUB + value.nano


def _optional_int(value: object) -> int | None:
    return int(value) if value is not None else None


__all__ = [
    "EligibilityResult",
    "EligibleInstrument",
    "SkipReason",
    "SkippedInstrument",
    "run_eligibility_filter",
]
