import sqlite3
from collections.abc import Iterable

from stonksbot.config import EligibilitySettings, RiskSettings
from stonksbot.data.moex_iss import Quotation
from stonksbot.data.store import CandleSnapshot, store_candle_snapshot
from stonksbot.db import bootstrap_database
from stonksbot.eligibility import run_eligibility_filter


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    bootstrap_database(connection, now_ms=0)
    return connection


def _insert_share(
    connection: sqlite3.Connection,
    *,
    uid: str,
    ticker: str,
    status: str = "approved",
    is_tradable: bool = True,
    lot: int = 10,
    avg_turnover_rub: int | None = 60_000_000,
    spread_bps: int | None = 4,
    data_status: str = "ok",
) -> None:
    connection.execute(
        """
        INSERT INTO instrument_reference (
          instrument_uid, ticker, instrument_kind, is_tradable, lot,
          min_price_increment_units, min_price_increment_nano, whitelist_status,
          avg_turnover_rub, spread_bps, data_status, source, source_version, as_of
        )
        VALUES (?, ?, 'share', ?, ?, 0, 10000000, ?, ?, ?, ?, 'moex_iss', 1, 0)
        """,
        (
            uid,
            ticker,
            int(is_tradable),
            lot,
            status,
            avg_turnover_rub,
            spread_bps,
            data_status,
        ),
    )


def _store_candles(
    connection: sqlite3.Connection,
    *,
    uid: str,
    days: Iterable[int],
    close_units: int = 100,
    volume: int = 1000,
) -> None:
    for day in days:
        store_candle_snapshot(
            connection,
            CandleSnapshot(
                instrument_uid=uid,
                ts=day,
                source_version=1,
                open=Quotation(close_units, 0),
                high=Quotation(close_units + 1, 0),
                low=Quotation(close_units - 1, 0),
                close=Quotation(close_units, 0),
                volume=volume,
                source="moex_iss",
                as_of=day,
            ),
        )


def _settings() -> tuple[EligibilitySettings, RiskSettings]:
    return (
        EligibilitySettings(
            max_lot_value_pct=30,
            max_spread_bps=50,
            min_turnover_rub=50_000_000,
            min_trading_days=2,
        ),
        RiskSettings(capital_rub=10_000),
    )


def test_eligibility_evaluates_only_approved_tickers_and_preserves_registry() -> None:
    connection = _connection()
    _insert_share(connection, uid="uid-sber", ticker="SBER")
    _store_candles(connection, uid="uid-sber", days=[10, 20])
    _insert_share(connection, uid="uid-tatn", ticker="TATN", data_status="data_conflict")
    _insert_share(connection, uid="uid-irao", ticker="IRAO", status="watch_only")
    _store_candles(connection, uid="uid-irao", days=[10, 20])
    eligibility, risk = _settings()

    result = run_eligibility_filter(
        connection,
        decision_ts=20,
        created_at=21,
        eligibility=eligibility,
        risk=risk,
        required_lookback=2,
    )

    assert [(item.ticker, item.instrument_uid) for item in result.eligible] == [
        ("SBER", "uid-sber")
    ]
    assert [(item.ticker, item.reason) for item in result.skipped] == [
        ("TATN", "data_conflict")
    ]
    assert (
        connection.execute(
            "SELECT whitelist_status FROM instrument_reference WHERE ticker = 'TATN'"
        ).fetchone()
        == ("approved",)
    )
    assert (
        connection.execute("SELECT instrument_uid, decision, reason FROM signals").fetchall()
        == [("uid-tatn", "skipped", "data_conflict")]
    )


def test_eligibility_skip_reason_precedence_is_deterministic() -> None:
    connection = _connection()
    _insert_share(
        connection,
        uid="uid-miss",
        ticker="MISS",
        avg_turnover_rub=1,
        spread_bps=500,
        lot=1000,
    )
    _store_candles(connection, uid="uid-miss", days=[20])
    _insert_share(connection, uid="uid-low", ticker="LOW", avg_turnover_rub=1, spread_bps=500)
    _store_candles(connection, uid="uid-low", days=[10, 20], volume=0)
    _insert_share(connection, uid="uid-wide", ticker="WIDE", avg_turnover_rub=60_000_000, spread_bps=51)
    _store_candles(connection, uid="uid-wide", days=[10, 20])
    _insert_share(connection, uid="uid-lot", ticker="LOT", avg_turnover_rub=60_000_000, spread_bps=4, lot=31)
    _store_candles(connection, uid="uid-lot", days=[10, 20], close_units=100)
    eligibility, risk = _settings()

    result = run_eligibility_filter(
        connection,
        decision_ts=20,
        created_at=21,
        eligibility=eligibility,
        risk=risk,
        required_lookback=2,
    )

    assert result.eligible == ()
    assert [(item.ticker, item.reason) for item in result.skipped] == [
        ("LOT", "lot_too_expensive"),
        ("LOW", "low_liquidity"),
        ("MISS", "data_missing"),
        ("WIDE", "wide_spread"),
    ]
    assert connection.execute(
        "SELECT COUNT(*) FROM signals WHERE decision = 'skipped'"
    ).fetchone() == (4,)


def test_eligibility_skip_is_single_signal_per_instrument_cycle_when_reason_changes() -> None:
    connection = _connection()
    _insert_share(
        connection,
        uid="uid-gazp",
        ticker="GAZP",
        is_tradable=False,
        avg_turnover_rub=1,
        spread_bps=500,
    )
    _store_candles(connection, uid="uid-gazp", days=[10, 20])
    eligibility, risk = _settings()

    first = run_eligibility_filter(
        connection,
        decision_ts=20,
        created_at=21,
        eligibility=eligibility,
        risk=risk,
        required_lookback=2,
    )
    connection.execute(
        "UPDATE instrument_reference SET is_tradable = 1 WHERE instrument_uid = 'uid-gazp'"
    )
    second = run_eligibility_filter(
        connection,
        decision_ts=20,
        created_at=22,
        eligibility=eligibility,
        risk=risk,
        required_lookback=2,
    )

    assert [(item.signal_id, item.reason) for item in first.skipped] == [(1, "not_trading")]
    assert [(item.signal_id, item.reason) for item in second.skipped] == [(1, "not_trading")]
    assert (
        connection.execute(
            """
            SELECT COUNT(*), GROUP_CONCAT(reason)
            FROM signals
            WHERE instrument_uid = 'uid-gazp'
              AND ts = 20
              AND decision = 'skipped'
            """
        ).fetchone()
        == (1, "not_trading")
    )
