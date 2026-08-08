"""Corporate actions: split adjustment + ticker history stitching (M1 data layer).

MOEX ISS publishes share splits at ``/iss/statistics/engines/stock/splits``
(columns: ``tradedate``, ``secid``, ``before``, ``after``) and, historically,
changeovers at ``/iss/cci/shares/securities/changeover``.  This module:

1. Parses split records into a ratio table.
2. Computes back-adjustment ratios (cumulative product of ``before/after``).
3. Applies the ratio to historical candles via ``adjusted`` flag.
4. Stitches ticker-history rows for renames (e.g. ``TCSG → T``).

No-lookahead discipline: split adjustment is retroactive — a split announced
on any known date adjusts all prior bars.  The adjustment is idempotent:
re-running with the same splits produces the same ``adjusted`` flags and no
duplicate rows (data-layer §3.2, insert-only).

The module is read-only from the broker side: it consumes MOEX ISS data only
and writes ``adjusted=1`` into the existing insert-only candle table without
altering price values (the ratio is recorded in the audit trail, not in-candle).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable

from stonksbot.data.moex_iss import _parse_epoch_ms
from stonksbot.data.store import VALID_DATA_SOURCES

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SplitRecord:
    """One MOEX ISS split record (secid, tradedate, before:after ratio)."""

    secid: str
    tradedate_epoch_ms: int
    before: int
    after: int


@dataclass(frozen=True)
class ChangeoverRecord:
    """One MOEX ISS changeover / rename record.

    Represents an identifier transition for a share (e.g. TCSG → T).
    ``from_secid`` is the old ticker, ``to_secid`` is the new one.
    ``tradedate_epoch_ms`` is the effective date.
    """

    from_secid: str
    to_secid: str
    tradedate_epoch_ms: int


@dataclass(frozen=True)
class SplitRatio:
    """Cumulative back-adjustment ratio for one secid.

    ``cumulative_ratio_numerator`` / ``cumulative_ratio_denominator`` is the
    product of all ``before/after`` factors up to and including the split date.
    Candles before the first split carry ratio 1/1.
    """

    secid: str
    split_date_epoch_ms: int
    cumulative_ratio_numerator: int
    cumulative_ratio_denominator: int


@dataclass(frozen=True)
class CorpActionsResult:
    """Return value for ``apply_split_adjustment``."""

    instrument_uid: str
    adjusted_count: int
    ratios_applied: tuple[SplitRatio, ...]


@dataclass(frozen=True)
class CorpActionsFullResult:
    """Aggregate return value for ``run_corp_actions`` pipeline driver.

    Collects per-instrument results for split adjustments and ticker history
    stitching, plus global counts for logging / monitoring.
    """

    splits_fetched: int
    changeovers_fetched: int
    split_adjustments: tuple[CorpActionsResult, ...]
    ticker_stitches: tuple[tuple[str, ...], ...]
    instruments_processed: int


# ---------------------------------------------------------------------------
# MOEX ISS split parsing
# ---------------------------------------------------------------------------


def _parse_splits_payload(payload: dict[str, Any]) -> list[SplitRecord]:
    """Parse the ``/iss/statistics/engines/stock/splits.json`` response.

    Expected table columns: ``['tradedate', 'secid', 'before', 'after']``.
    """
    splits_table = payload.get("splits")
    if not isinstance(splits_table, dict):
        raise TypeError("MOEX ISS splits payload missing 'splits' table")

    columns = splits_table.get("columns")
    rows = splits_table.get("data")
    if not isinstance(rows, list):
        raise TypeError("MOEX ISS splits.data must be a list")
    if not rows:
        return []
    if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        raise ValueError("MOEX ISS splits.columns must be a list of strings")

    required = {"tradedate", "secid", "before", "after"}
    missing = required.difference(columns)
    if missing:
        raise ValueError(f"MOEX ISS splits table missing columns: {sorted(missing)}")

    records: list[SplitRecord] = []
    for row in rows:
        if not isinstance(row, list):
            raise TypeError("MOEX ISS split row must be a list")
        values = dict(zip(columns, row, strict=True))

        secid = str(values["secid"]).strip().upper()
        if not secid:
            raise ValueError("MOEX ISS split secid must be non-empty")

        tradedate = _parse_epoch_ms(str(values["tradedate"]))

        before = values["before"]
        after = values["after"]
        if isinstance(before, bool) or not isinstance(before, int) or before <= 0:
            raise ValueError(f"MOEX ISS split 'before' must be a positive int, got {before!r}")
        if isinstance(after, bool) or not isinstance(after, int) or after <= 0:
            raise ValueError(f"MOEX ISS split 'after' must be a positive int, got {after!r}")

        records.append(
            SplitRecord(
                secid=secid,
                tradedate_epoch_ms=tradedate,
                before=before,
                after=after,
            )
        )

    return records


def loads_splits(payload: str) -> list[SplitRecord]:
    """Parse a JSON string into ``SplitRecord`` rows."""
    data = json.loads(payload)
    return _parse_splits_payload(data)


def fetch_splits(
    read_text: Callable[[str], str] | None = None,
) -> list[SplitRecord]:
    """Fetch all historical splits from MOEX ISS (read-only).

    Uses the public ISS endpoint without authentication — suitable for
    headless / CI runs.
    """
    reader = read_text or _default_reader
    payload = reader(
        "https://iss.moex.com/iss/statistics/engines/stock/splits.json"
    )
    return loads_splits(payload)


def _default_reader(url: str) -> str:
    from urllib.request import urlopen

    with urlopen(url, timeout=30) as resp:
        return resp.read().decode("utf-8")


# ---------------------------------------------------------------------------
# Changeover parsing
# ---------------------------------------------------------------------------


def _parse_changeover_payload(payload: dict[str, Any]) -> list[ChangeoverRecord]:
    """Parse the ``/iss/cci/shares/securities/changeover.json`` response.

    Expected columns: ``['fromsecid', 'tosecid', 'tradedate']``.
    """
    co_table = payload.get("changeover")
    if not isinstance(co_table, dict):
        raise TypeError("MOEX ISS changeover payload missing 'changeover' table")

    columns = co_table.get("columns")
    rows = co_table.get("data")
    if not isinstance(rows, list):
        raise TypeError("MOEX ISS changeover.data must be a list")
    if not rows:
        return []
    if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        raise ValueError("MOEX ISS changeover.columns must be a list of strings")

    required = {"fromsecid", "tosecid", "tradedate"}
    missing = required.difference(columns)
    if missing:
        raise ValueError(f"MOEX ISS changeover table missing columns: {sorted(missing)}")

    records: list[ChangeoverRecord] = []
    for row in rows:
        if not isinstance(row, list):
            raise TypeError("MOEX ISS changeover row must be a list")
        values = dict(zip(columns, row, strict=True))

        from_secid = str(values["fromsecid"]).strip().upper()
        to_secid = str(values["tosecid"]).strip().upper()
        if not from_secid or not to_secid:
            raise ValueError("changeover from/to secid must be non-empty")
        if from_secid == to_secid:
            continue  # self-reference is a no-op

        tradedate = _parse_epoch_ms(str(values["tradedate"]))
        records.append(
            ChangeoverRecord(
                from_secid=from_secid,
                to_secid=to_secid,
                tradedate_epoch_ms=tradedate,
            )
        )

    return records


def loads_changeovers(payload: str) -> list[ChangeoverRecord]:
    """Parse a JSON string into ``ChangeoverRecord`` rows."""
    data = json.loads(payload)
    return _parse_changeover_payload(data)


def fetch_changeovers(
    read_text: Callable[[str], str] | None = None,
) -> list[ChangeoverRecord]:
    """Fetch all historical changeovers from MOEX ISS (read-only).

    Uses the public ISS endpoint without authentication — suitable for
    headless / CI runs.
    """
    reader = read_text or _default_reader
    payload = reader(
        "https://iss.moex.com/iss/cci/shares/securities/changeover.json"
    )
    return loads_changeovers(payload)


# ---------------------------------------------------------------------------
# Split ratio computation
# ---------------------------------------------------------------------------


def compute_split_ratios(
    splits: Sequence[SplitRecord],
) -> tuple[SplitRatio, ...]:
    """Compute cumulative back-adjustment ratios for each secid.

    For each secid, splits are sorted by date ascending; the cumulative
    product of ``before/after`` factors is maintained as a pair of integers
    (numerator, denominator) to preserve exact arithmetic.

    Returns a sorted tuple of ``SplitRatio`` — one per unique (secid, split_date)
    pair.  If no splits exist for a secid, no ratio row is emitted.
    """
    # Group by secid.
    by_secid: dict[str, list[SplitRecord]] = {}
    for sp in splits:
        by_secid.setdefault(sp.secid, []).append(sp)

    result: list[SplitRatio] = []
    for secid in sorted(by_secid):
        secid_splits = sorted(by_secid[secid], key=lambda s: s.tradedate_epoch_ms)

        # Cumulative ratio as a fraction (num/den), reduced at each step.
        cum_num: int = 1
        cum_den: int = 1
        for sp in secid_splits:
            # Multiply by before/after.
            cum_num *= sp.before
            cum_den *= sp.after

            # Reduce by GCD.
            g = _gcd(cum_num, cum_den)
            cum_num //= g
            cum_den //= g

            result.append(
                SplitRatio(
                    secid=secid,
                    split_date_epoch_ms=sp.tradedate_epoch_ms,
                    cumulative_ratio_numerator=cum_num,
                    cumulative_ratio_denominator=cum_den,
                )
            )

    return tuple(result)


def _gcd(a: int, b: int) -> int:
    """Euclidean GCD for non-negative integers."""
    a = abs(a)
    b = abs(b)
    while b:
        a, b = b, a % b
    return a


# ---------------------------------------------------------------------------
# Apply split adjustment (idempotent, set adjusted=1)
# ---------------------------------------------------------------------------


def apply_split_adjustment(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    ratios: Sequence[SplitRatio],
    as_of: int,
) -> CorpActionsResult:
    """Mark historical candles as adjusted for a secid's split history.

    For each ratio entry, candles with ``ts < split_date`` get
    ``adjusted=1``.  Because the table is insert-only and ``adjusted`` is a
    boolean flag, re-running is idempotent: already-adjusted bars stay at 1.

    The function resolves ``instrument_uid`` from the ``instrument_reference``
    ticker, then matches ratios against the ticker's secid (the secid must
    match the ticker column for the instrument).

    Returns ``CorpActionsResult`` with the count of rows set to adjusted.
    """
    if not ratios:
        raise ValueError("ratios must be non-empty")

    # Resolve the ticker from the instrument_uid.
    row = connection.execute(
        """
        SELECT ticker
        FROM instrument_reference
        WHERE instrument_uid = ?
          AND instrument_kind = 'share'
        """,
        (instrument_uid,),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"no share instrument_reference for {instrument_uid}; "
            "seed the registry first"
        )
    ticker = str(row[0])

    # Ratios must share the same secid (ticker).
    secids = {r.secid for r in ratios}
    if len(secids) > 1:
        raise ValueError(
            f"all ratios must share the same secid for {instrument_uid}, "
            f"got {sorted(secids)}"
        )
    secid = secids.pop()

    # Apply adjusted=1 for all bars before each split date.
    adjusted_count = 0
    for ratio in ratios:
        cursor = connection.execute(
            """
            UPDATE candles
            SET adjusted = 1
            WHERE instrument_uid = ?
              AND interval = '1day'
              AND ts < ?
              AND adjusted = 0
            """,
            (instrument_uid, ratio.split_date_epoch_ms),
        )
        adjusted_count += cursor.rowcount

    # Record the adjustment in the audit trail.
    detail = json.dumps(
        {
            "instrument_uid": instrument_uid,
            "ticker": ticker,
            "secid": secid,
            "ratios": [
                {
                    "split_date": ratio.split_date_epoch_ms,
                    "numerator": ratio.cumulative_ratio_numerator,
                    "denominator": ratio.cumulative_ratio_denominator,
                }
                for ratio in ratios
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    connection.execute(
        """
        INSERT INTO audit_journal (ts, event, actor, detail)
        VALUES (?, 'split_adjustment', ?, ?)
        """,
        (as_of, "system", detail),
    )

    return CorpActionsResult(
        instrument_uid=instrument_uid,
        adjusted_count=adjusted_count,
        ratios_applied=tuple(ratios),
    )


# ---------------------------------------------------------------------------
# Ticker history stitching (identifier_history)
# ---------------------------------------------------------------------------


def stitch_ticker_history(
    connection: sqlite3.Connection,
    *,
    instrument_uid: str,
    changeovers: Sequence[ChangeoverRecord],
    as_of: int,
) -> tuple[str, ...]:
    """Stitch identifier_history rows for ticker renames.

    For each changeover where ``from_secid`` matches the instrument's current
    ticker, appends a ``(from_secid, to_secid, effective_date)`` tuple to the
    existing ``identifier_history`` JSON column.

    Idempotent: a changeover whose ``from_secid`` is already present in the
    stored history is skipped.

    Returns the full tuple of identifier transitions stored after the update.
    """
    if not changeovers:
        raise ValueError("changeovers must be non-empty")

    # Resolve the current ticker.
    row = connection.execute(
        """
        SELECT ticker
        FROM instrument_reference
        WHERE instrument_uid = ?
          AND instrument_kind = 'share'
        """,
        (instrument_uid,),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"no share instrument_reference for {instrument_uid}; "
            "seed the registry first"
        )
    current_ticker = str(row[0])
    ticker_upper = current_ticker.strip().upper()

    # Follow rename chains backwards from the current ticker.
    # A chain X→Y→Z (current) means: first X renamed to Y, then Y renamed to Z.
    # We walk backwards: start at the current ticker, find the changeover whose
    # to_secid points at it, then follow that changeover's from_secid, and so on.
    co_by_to: dict[str, ChangeoverRecord] = {}
    for co in changeovers:
        key = co.to_secid.strip().upper()
        if key not in co_by_to:
            co_by_to[key] = co

    chain: list[ChangeoverRecord] = []
    visited: set[str] = set()
    cursor = ticker_upper
    while cursor in co_by_to and co_by_to[cursor] not in visited:
        co = co_by_to[cursor]
        visited.add(co)
        chain.append(co)
        cursor = co.from_secid.strip().upper()

    if not chain:
        return ()

    # Read existing history.
    ref_row = connection.execute(
        """
        SELECT identifier_history
        FROM instrument_reference
        WHERE instrument_uid = ?
        """,
        (instrument_uid,),
    ).fetchone()
    existing: list[tuple[str, str, int]] = []
    if ref_row and ref_row[0]:
        try:
            parsed = json.loads(str(ref_row[0]))
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, list) and len(item) >= 3:
                        existing.append((str(item[0]), str(item[1]), int(item[2])))
        except (json.JSONDecodeError, TypeError, ValueError):
            existing = []

    existing_from = {item[0] for item in existing}

    new_entries: list[tuple[str, str, int]] = []
    for co in chain:
        if co.from_secid in existing_from:
            continue  # idempotent skip
        new_entries.append((co.from_secid, co.to_secid, co.tradedate_epoch_ms))

    if not new_entries:
        return tuple(tuple(item) for item in existing)

    all_entries = existing + new_entries
    # Sort by effective date for chronological ordering.
    all_entries.sort(key=lambda e: e[2])

    history_json = json.dumps(all_entries, separators=(",", ":"))
    connection.execute(
        """
        UPDATE instrument_reference
        SET identifier_history = ?,
            source_version = source_version + 1,
            as_of = ?
        WHERE instrument_uid = ?
        """,
        (history_json, as_of, instrument_uid),
    )

    # Audit journal.
    detail = json.dumps(
        {
            "instrument_uid": instrument_uid,
            "ticker": current_ticker,
            "new_transitions": [
                {"from": n[0], "to": n[1], "date": n[2]} for n in new_entries
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    connection.execute(
        """
        INSERT INTO audit_journal (ts, event, actor, detail)
        VALUES (?, 'ticker_history_update', ?, ?)
        """,
        (as_of, "system", detail),
    )

    return tuple(tuple(item) for item in all_entries)


# ---------------------------------------------------------------------------
# Validated batch helpers (for callers that aggregate MOEX ISS payloads)
# ---------------------------------------------------------------------------


def _validate_source(source: str) -> None:
    if source not in VALID_DATA_SOURCES:
        raise ValueError(f"source must be one of {sorted(VALID_DATA_SOURCES)}")


# ---------------------------------------------------------------------------
# Pipeline driver (fetch → compute → apply → stitch)
# ---------------------------------------------------------------------------


def run_corp_actions(
    connection: sqlite3.Connection,
    instrument_uids: Sequence[str],
    *,
    as_of: int,
    read_splits: Callable[[str], str] | None = None,
    read_changeovers: Callable[[str], str] | None = None,
) -> CorpActionsFullResult:
    """Run the full corporate-actions pipeline for one or more instruments.

    Orchestrates:
    1. Fetch all splits from MOEX ISS and compute cumulative ratios.
    2. For each instrument whose ticker appears in the ratio table, apply
       split adjustment (idempotent, ``adjusted=1`` on historical bars).
    3. Fetch all changeovers from MOEX ISS and stitch ticker history for
       instruments whose current ticker is part of a rename chain.

    Parameters
    ----------
    connection : sqlite3.Connection
        Open transaction on the versioned store.
    instrument_uids : Sequence[str]
        Instrument UIDs to process — only those with matching splits or
        changeovers are touched.
    as_of : int
        Wall-clock epoch-ms UTC for audit journal and version bumps.
    read_splits : Callable[[str], str] | None
        HTTP reader for splits endpoint (``read_text`` callback). Defaults
        to ``urlopen``.
    read_changeovers : Callable[[str], str] | None
        HTTP reader for changeover endpoint. Defaults to ``urlopen``.

    Raises
    ------
    ValueError
        On payload parse errors, empty ratio sets, or unknown instruments.
    """
    if not instrument_uids:
        raise ValueError("instrument_uids must be non-empty")

    # --- Phase 1: fetch splits → compute ratios ---
    splits = fetch_splits(read_text=read_splits)
    ratios = compute_split_ratios(splits)

    # --- Phase 2: apply split adjustment per instrument ---
    split_results: list[CorpActionsResult] = []
    for uid in instrument_uids:
        if not ratios:
            break
        # Resolve ticker → check if any ratio matches.
        row = connection.execute(
            """
            SELECT ticker
            FROM instrument_reference
            WHERE instrument_uid = ?
              AND instrument_kind = 'share'
            """,
            (uid,),
        ).fetchone()
        if row is None:
            continue
        ticker = str(row[0]).strip().upper()
        # Filter ratios for this ticker's secid.
        matching_ratios = tuple(r for r in ratios if r.secid == ticker)
        if not matching_ratios:
            continue
        result = apply_split_adjustment(
            connection,
            instrument_uid=uid,
            ratios=matching_ratios,
            as_of=as_of,
        )
        split_results.append(result)

    # --- Phase 3: fetch changeovers → stitch ticker history ---
    changeovers = fetch_changeovers(read_text=read_changeovers)
    ticker_results: list[tuple[str, ...]] = []
    for uid in instrument_uids:
        if not changeovers:
            break
        result = stitch_ticker_history(
            connection,
            instrument_uid=uid,
            changeovers=changeovers,
            as_of=as_of,
        )
        if result:
            # result is tuple[tuple[str, ...]] (one tuple per transition);
            # extend the flat list with each transition tuple.
            ticker_results.extend(result)

    return CorpActionsFullResult(
        splits_fetched=len(splits),
        changeovers_fetched=len(changeovers),
        split_adjustments=tuple(split_results),
        ticker_stitches=tuple(ticker_results),
        instruments_processed=len(instrument_uids),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


__all__ = [
    "ChangeoverRecord",
    "CorpActionsFullResult",
    "CorpActionsResult",
    "SplitRatio",
    "SplitRecord",
    "apply_split_adjustment",
    "compute_split_ratios",
    "fetch_changeovers",
    "fetch_splits",
    "loads_changeovers",
    "loads_splits",
    "run_corp_actions",
    "stitch_ticker_history",
]
