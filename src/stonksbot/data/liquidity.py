"""Liquidity stats computation from candle data.

Computes ``avg_turnover_rub`` and ``spread_bps`` from historical daily
candles and stores them into ``instrument_reference`` via the quality
module's ``update_instrument_liquidity_stats`` sink.

Design decisions
----------------
* **Average daily turnover** — mean of ``volume × close_price`` over the
  supplied candle window.  The result is stored as nanorubles (integer)
  to match ``instrument_reference.avg_turnover_rub INTEGER``.
* **Spread proxy** — when bid-ask depth is unavailable, use the
  high-low range as a proxy for the intraday spread.  For each bar::

      spread_bps = (high - low) / ((high + low) / 2) × 10000

  The per-bar values are averaged and returned as integer basis points.
  This is a conservative upper bound on the true bid-ask spread.

* **Version bump** — ``update_liquidity_stats`` bumps ``source_version``
  and ``as_of`` on ``instrument_reference`` so the change is auditable.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from collections.abc import Sequence

from stonksbot.data import quality
from stonksbot.data.moex_iss import Quotation

_NANOS_PER_UNIT = 1_000_000_000


@dataclass(frozen=True)
class LiquidityStats:
    """Computed liquidity metrics for one instrument."""

    avg_turnover_rub: int  # nanorubles
    spread_bps: int  # integer basis points


def _price_to_nanos(price: Quotation) -> int:
    return price.units * _NANOS_PER_UNIT + price.nano


def compute_avg_turnover_rub(
    candles: Sequence[quality.CandleSnapshot],
) -> int:
    """Compute average daily turnover from candle data.

    Parameters
    ----------
    candles:
        Non-empty sequence of daily candle snapshots.  Each candle's
        ``volume`` is multiplied by its ``close`` price to obtain the
        daily turnover in nanorubles.

    Returns
    -------
    int
        Average daily turnover in nanorubles (floor division).

    Raises
    ------
    ValueError
        If *candles* is empty or any volume is negative.
    """
    if not candles:
        raise ValueError("candles must be non-empty")

    total_nanos: int = 0
    for candle in candles:
        if candle.volume < 0:
            raise ValueError("volume must be non-negative")
        close_nanos = _price_to_nanos(candle.close)
        turnover_nanos = candle.volume * close_nanos
        total_nanos += turnover_nanos

    return total_nanos // len(candles)


def compute_spread_bps(
    candles: Sequence[quality.CandleSnapshot],
) -> int:
    """Compute average high-low spread as a proxy for bid-ask spread.

    For each bar::

        spread_bps = (high - low) / ((high + low) / 2) × 10000

    The per-bar values are averaged and returned as integer basis points.

    Parameters
    ----------
    candles:
        Non-empty sequence of daily candle snapshots.

    Returns
    -------
    int
        Average spread in integer basis points.

    Raises
    ------
    ValueError
        If *candles* is empty or any bar has ``high <= low``.
    """
    if not candles:
        raise ValueError("candles must be non-empty")

    total_bps: int = 0
    count: int = 0
    for candle in candles:
        high_nanos = _price_to_nanos(candle.high)
        low_nanos = _price_to_nanos(candle.low)

        if high_nanos <= low_nanos:
            raise ValueError("high must be greater than low")

        mid_nanos = (high_nanos + low_nanos) // 2
        if mid_nanos == 0:
            continue

        spread_nanos = high_nanos - low_nanos
        bar_bps = (spread_nanos * 10000) // mid_nanos
        total_bps += bar_bps
        count += 1

    if count == 0:
        return 0

    return total_bps // count


def update_liquidity_stats(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    avg_turnover_rub: int,
    spread_bps: int,
    as_of: int,
) -> None:
    """Compute and persist liquidity stats for one instrument.

    Validates inputs, updates ``instrument_reference``, and bumps
    ``source_version`` atomically.

    Parameters
    ----------
    connection:
        SQLite connection (caller must commit).
    instrument_uid:
        Target instrument.
    avg_turnover_rub:
        Average daily turnover in nanorubles (non-negative integer).
    spread_bps:
        Average spread in basis points (non-negative integer).
    as_of:
        Epoch-ms timestamp marking when these stats were computed.

    Raises
    ------
    ValueError
        If the instrument does not exist in ``instrument_reference``.
    """
    quality.update_instrument_liquidity_stats(
        connection,
        instrument_uid=instrument_uid,
        avg_turnover_rub=avg_turnover_rub,
        spread_bps=spread_bps,
        as_of=as_of,
    )


__all__ = [
    "LiquidityStats",
    "compute_avg_turnover_rub",
    "compute_spread_bps",
    "update_liquidity_stats",
]
