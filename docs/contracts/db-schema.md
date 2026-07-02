# Contract — SQLite schema DDL (TZ §5.1)

> **Status:** M0/M1 contract, implemented by `src/stonksbot/db.py`; schema hardening added on 2026-06-30.
> This is the **build-ready DDL** the DB layer creates. It bakes the irreversible type/key/enum choices.
> **`docs/frozen-decisions.md` wins.** Enum vocabularies below are **frozen** — a divergent enum silently weakens an invariant.
> **[verify whq6u1gxe]** = a note pending the research workflow (index source, dividend source).
> Pairs with [config-and-secrets.md](config-and-secrets.md) and [tax-and-dividends.md](tax-and-dividends.md).

---

## 1. Type rules (non-negotiable)
- **Money/price = NEVER float.** Store the T-Invest **Quotation**: `*_units` INTEGER + `*_nano` INTEGER, where
  value = `units + nano/1e9`. Applies to every price, `min_price_increment`, amount, commission, dividend.
  Exact equality is required for reconciliation/idempotency. Convert to `Decimal` for research math only.
  - Current DB hardening rule for prices, market data, commissions, dividends, and `min_price_increment`:
    `units >= 0`, `0 <= nano <= 999_999_999`, and the pair must be `> 0` where a price/dividend/tick is present.
  - `cash_events.amount_*` is the signed accounting surface; its exact sign policy is intentionally separate
    from market-price hardening.
- **Timestamps = INTEGER epoch milliseconds UTC.** Never TEXT/native datetime. Display tz only at the edges.
- **`instrument_uid` = TEXT**, the primary identifier (not FIGI).
- **Booleans = INTEGER `0|1`** (SQLite has no bool; Postgres maps to BOOLEAN later).
- **JSON = TEXT** holding JSON (Postgres → JSONB later).
- **Provenance:** data tables (`instrument_reference`, `candles`, `dividends`, `fills`) carry `source`,
  `source_version`, `as_of` (epoch-ms). New loads = a **new `source_version`** (no silent overwrite).
  For candle-series M1 ingest, `source_version` allocation is `1 + MAX(source_version)` per
  `(instrument_uid, interval)` per ingest run (DECIDED 2026-07-02, ADR-0009).
- **Postgres-compat (M6):** INTEGER→BIGINT for epoch-ms/units, `INTEGER PRIMARY KEY`→identity, TEXT-JSON→JSONB.

## 2. Frozen enum vocabularies (must match config + frozen-decisions exactly)
| Field | Allowed values |
| --- | --- |
| `instrument_reference.instrument_kind` | `share`, `index` |
| `instrument_reference.whitelist_status` | `approved`, `managed_only`, `watch_only`, `blocked`, `pending` (NULL for indices) |
| `instrument_reference.data_status` | `ok`, `data_conflict` |
| `signals.decision` | `candidate`, `selected`, `skipped`, `risk_rejected` |
| `signals.reason` (skip codes; NULL unless `decision='skipped'`) | `lot_too_expensive`, `low_liquidity`, `wide_spread`, `not_trading`, `data_missing`, `data_conflict` (frozen-decisions.md, "Strategy, data & backtest honesty" (per-cycle eligibility row)) |
| `proposals.state` | `awaiting_confirmation`, `confirmed`, `rejected`, `expired` |
| `orders.side` | `buy`, `sell` |
| `orders.type` | `LIMIT` (only — market/bestprice are hard-rejected upstream, not storable) |
| `orders.state` | `submitted`, `partially_filled`, `filled`, `cancel_requested`, `cancelled`, `reconcile_required` |
| `positions.source` | `bot`, `manual_adopted`, `managed_only` |
| `positions.state` | `open`, `closed` |
| `positions.close_reason` | `risk`, `trend`, `target_trailing`, `time`, `manual` |
| `cash_events.type` | `deposit`, `withdrawal`, `commission`, `tax`, `dividend` |
| `reconciliations.result` | `clean`, `mismatch`, `blocked` |
| `control_state.mode` | `running`, `paused`, `killed`, `blocked_reconciliation_mismatch` |

## 3. DDL

```sql
PRAGMA foreign_keys = ON;
-- bootstrap sets PRAGMA user_version = 4 after creating the current schema and
-- rejects existing core tables with any other user_version instead of silently
-- running against stale CHECK constraints.

-- 3.1 Reference data --------------------------------------------------------
CREATE TABLE instrument_reference (
  instrument_uid            TEXT PRIMARY KEY,                    -- T-Invest uid (not FIGI)
  ticker                    TEXT NOT NULL,
  instrument_kind           TEXT NOT NULL CHECK (instrument_kind IN ('share','index')),
  is_tradable               INTEGER NOT NULL CHECK (is_tradable IN (0,1)),  -- indices = 0
  lot                       INTEGER CHECK (lot IS NULL OR lot > 0), -- shares/lot (NULL for index)
  min_price_increment_units INTEGER,
  min_price_increment_nano  INTEGER CHECK (min_price_increment_nano IS NULL
                              OR min_price_increment_nano BETWEEN 0 AND 999999999),
  currency                  TEXT,
  trading_status            TEXT,                                -- last SecurityTradingStatus
  whitelist_status          TEXT CHECK (whitelist_status IN
                              ('approved','managed_only','watch_only','blocked','pending')),
  first_1day_candle_date    INTEGER,                             -- epoch-ms UTC; true history depth
  avg_turnover_rub          INTEGER,                             -- liquidity stat (rounded ₽)
  spread_bps                INTEGER,                             -- for 0.50% filter + ranking
  data_status               TEXT NOT NULL DEFAULT 'ok'
                              CHECK (data_status IN ('ok','data_conflict')),
  identifier_history        TEXT,                                -- JSON [{ticker,uid,from,to}] e.g. TCSG->T
  source                    TEXT NOT NULL,
  source_version            INTEGER NOT NULL,
  as_of                     INTEGER NOT NULL,
  -- indices: non-tradable, no whitelist; shares: tradable flag + whitelist vocabulary
  CHECK ((instrument_kind = 'index' AND is_tradable = 0 AND whitelist_status IS NULL)
      OR (instrument_kind = 'share' AND whitelist_status IS NOT NULL)),
  CHECK ((min_price_increment_units IS NULL AND min_price_increment_nano IS NULL)
      OR (min_price_increment_units IS NOT NULL
          AND min_price_increment_nano IS NOT NULL
          AND min_price_increment_units >= 0
          AND min_price_increment_nano >= 0
          AND (min_price_increment_units > 0 OR min_price_increment_nano > 0)))
);
-- IMOEX (price) and MCFTR (total-return) live here as instrument_kind='index'
-- (is_tradable=0, whitelist_status NULL) so benchmarks + market-regime have a home.
-- Resolved (research whq6u1gxe): index candles come from MOEX ISS -> candles.source='moex_iss'
-- (engine=stock, market=index, interval=24). T-Invest exposes index LAST PRICE only.
-- Benchmark resolution: config `benchmarks` symbols resolve to instrument_reference rows by TICKER with
-- instrument_kind='index' (index_source secids = IMOEX, MCFTR); 'cash' and 'equal_weight' are SYNTHETIC
-- benchmarks with no DB row.
-- Pre-T-Invest uids (M1 interim, DECIDED 2026-07-02, ADR-0009 - owner decision 2.1):
-- rows seeded before the T-Invest reference refresh use synthetic 'moex_iss:{kind}:{SECID}' uids
-- (data/registry.py). Index uids are effectively permanent (no T-Invest index-candle leg ever exists);
-- share uids are placeholders re-stitched by ISIN via identifier_history (data-layer contract section 2).

CREATE TABLE candles (
  instrument_uid TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  interval       TEXT NOT NULL CHECK (interval IN ('1day')),     -- MVP = D1 only
  ts             INTEGER NOT NULL,                               -- epoch-ms UTC, canonical bar timestamp
  source_version INTEGER NOT NULL,
  open_units  INTEGER NOT NULL CHECK (open_units >= 0),
  open_nano   INTEGER NOT NULL CHECK (open_nano BETWEEN 0 AND 999999999),
  high_units  INTEGER NOT NULL CHECK (high_units >= 0),
  high_nano   INTEGER NOT NULL CHECK (high_nano BETWEEN 0 AND 999999999),
  low_units   INTEGER NOT NULL CHECK (low_units >= 0),
  low_nano    INTEGER NOT NULL CHECK (low_nano BETWEEN 0 AND 999999999),
  close_units INTEGER NOT NULL CHECK (close_units >= 0),
  close_nano  INTEGER NOT NULL CHECK (close_nano BETWEEN 0 AND 999999999),
  volume      INTEGER NOT NULL CHECK (volume >= 0),              -- integer shares/lots
  is_complete INTEGER NOT NULL CHECK (is_complete IN (0,1)),     -- =1 ONLY when the bar reflects close_definition's FINAL close (see §4) — no-lookahead gate
  is_stale    INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0,1)),
  adjusted    INTEGER NOT NULL DEFAULT 0 CHECK (adjusted IN (0,1)),  -- split-adjusted
  source      TEXT NOT NULL,                                     -- 'tinvest' | 'moex_iss'
  as_of       INTEGER NOT NULL,
  CHECK (open_units > 0 OR open_nano > 0),
  CHECK (high_units > 0 OR high_nano > 0),
  CHECK (low_units > 0 OR low_nano > 0),
  CHECK (close_units > 0 OR close_nano > 0),
  PRIMARY KEY (instrument_uid, interval, ts, source_version)     -- new load = new version, no overwrite
);

CREATE TABLE dividends (
  instrument_uid TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  -- T-Invest GetDividends has NO ex_dividend_date: derive ex_date = last_buy_date + 1 trading day (T+).
  last_buy_date  INTEGER NOT NULL,                               -- epoch-ms UTC (last day to buy WITH the dividend)
  ex_date        INTEGER,                                        -- epoch-ms UTC, DERIVED (last_buy_date + 1 trading day)
  record_date    INTEGER,                                        -- epoch-ms UTC (GetDividends 'to' filters on this)
  payment_date   INTEGER,                                        -- epoch-ms UTC
  declared_date  INTEGER,                                        -- epoch-ms UTC
  gross_units    INTEGER NOT NULL CHECK (gross_units >= 0),      -- GROSS per-share (API field 'dividend_net' is mislabeled GROSS)
  gross_nano     INTEGER NOT NULL CHECK (gross_nano BETWEEN 0 AND 999999999),
  dividend_type  TEXT,                                           -- GetDividends dividend_type (ordinary/special/interim — affects gap block + total-return)
  close_price_units INTEGER CHECK (close_price_units IS NULL OR close_price_units >= 0), -- optional
  close_price_nano  INTEGER CHECK (close_price_nano IS NULL OR close_price_nano BETWEEN 0 AND 999999999),
  currency       TEXT NOT NULL,
  source         TEXT NOT NULL,                                  -- 'tinvest' (GetDividends); splits/renames -> 'moex_iss'
  source_version INTEGER NOT NULL,
  as_of          INTEGER NOT NULL,
  CHECK (gross_units > 0 OR gross_nano > 0),
  CHECK ((close_price_units IS NULL AND close_price_nano IS NULL)
      OR (close_price_units IS NOT NULL
          AND close_price_nano IS NOT NULL
          AND close_price_units >= 0
          AND close_price_nano >= 0
          AND (close_price_units > 0 OR close_price_nano > 0))),
  PRIMARY KEY (instrument_uid, last_buy_date, source_version)
);

CREATE TABLE data_conflicts (
  id             INTEGER PRIMARY KEY,
  instrument_uid TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  ts             INTEGER NOT NULL,
  kind           TEXT NOT NULL CHECK (kind IN ('close_divergence','missing_bar','duplicate_bar')),
  detail         TEXT,                                           -- JSON {tinvest, iss, divergence_pct}
  resolved       INTEGER NOT NULL DEFAULT 0 CHECK (resolved IN (0,1)),
  resolved_as_of INTEGER,                                        -- epoch-ms when the conflict stopped blocking new entries
  as_of          INTEGER NOT NULL,
  CHECK ((resolved = 0 AND resolved_as_of IS NULL)
      OR (resolved = 1 AND resolved_as_of IS NOT NULL AND resolved_as_of >= as_of))
);

-- 3.2 Strategy / decision flow ---------------------------------------------
CREATE TABLE signals (
  id             INTEGER PRIMARY KEY,
  instrument_uid TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  ts             INTEGER NOT NULL,                               -- epoch-ms UTC: the acted-on D1 close
  features       TEXT,                                           -- JSON snapshot (MA20/MA50, pullback, r/r, spread)
  decision       TEXT NOT NULL CHECK (decision IN
                   ('candidate','selected','skipped','risk_rejected')),
  reason         TEXT CHECK (
                   (decision = 'skipped'
                    AND reason IS NOT NULL
                    AND reason IN ('lot_too_expensive','low_liquidity','wide_spread','not_trading','data_missing','data_conflict'))
                   OR (decision IN ('candidate','selected','risk_rejected') AND reason IS NULL)),
                                                                 -- frozen skip vocab §2
  created_at     INTEGER NOT NULL
);
-- Risk rejection is recorded HERE only (decision='risk_rejected', no order row);
-- risk diagnostics are not new signals.reason codes unless M4 pins a separate vocabulary in the same change.
-- decision='selected' -> exactly one proposal is created.

CREATE TABLE proposals (
  proposal_id      TEXT PRIMARY KEY,                             -- uuid
  signal_id        INTEGER NOT NULL REFERENCES signals(id),
  created_at       INTEGER NOT NULL,
  ttl_ms           INTEGER NOT NULL,                             -- wall-clock TTL
  telegram_user_id INTEGER NOT NULL,                            -- whitelisted user bound to this proposal
  state            TEXT NOT NULL CHECK (state IN
                     ('awaiting_confirmation','confirmed','rejected','expired'))
);

CREATE TABLE orders (
  order_id        TEXT NOT NULL PRIMARY KEY
                  CHECK (length(trim(order_id)) > 0),           -- CLIENT idempotency key (every PostOrder)
  proposal_id     TEXT REFERENCES proposals(proposal_id),       -- NULL for protective exits
  position_id     INTEGER REFERENCES positions(id),             -- required for protective sell exits
  instrument_uid  TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  account_id      TEXT NOT NULL,                                 -- guarded bot account; assert == config.account_id at submit AND reconcile [LAW]
  side            TEXT NOT NULL CHECK (side IN ('buy','sell')),
  type            TEXT NOT NULL CHECK (type = 'LIMIT'),         -- LIMIT only [LAW]
  price_units     INTEGER NOT NULL CHECK (price_units >= 0),
  price_nano      INTEGER NOT NULL CHECK (price_nano BETWEEN 0 AND 999999999),
  lots            INTEGER NOT NULL CHECK (lots > 0),
  state           TEXT NOT NULL CHECK (state IN
                    ('submitted','partially_filled','filled','cancel_requested','cancelled','reconcile_required')),
  broker_order_id TEXT,
  attempts        INTEGER NOT NULL DEFAULT 0,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL,
  CHECK (price_units > 0 OR price_nano > 0),
  CHECK ((side = 'buy'  AND proposal_id IS NOT NULL AND position_id IS NULL)
      OR (side = 'sell' AND proposal_id IS NULL     AND position_id IS NOT NULL))
);
-- BUY entry orders must point at a confirmed proposal whose signal is selected.
-- SELL protective exits must point at an open same-account/same-instrument position and lots <= held qty.
-- These are schema triggers in the MVP DDL; execution code still re-checks at submit/reconcile.

CREATE TABLE fills (
  id               INTEGER PRIMARY KEY,
  order_id         TEXT NOT NULL REFERENCES orders(order_id),
  ts               INTEGER NOT NULL,
  price_units      INTEGER NOT NULL CHECK (price_units >= 0),
  price_nano       INTEGER NOT NULL CHECK (price_nano BETWEEN 0 AND 999999999),
  qty              INTEGER NOT NULL CHECK (qty > 0),
  commission_units INTEGER NOT NULL CHECK (commission_units >= 0),
  commission_nano  INTEGER NOT NULL CHECK (commission_nano BETWEEN 0 AND 999999999),
  source           TEXT NOT NULL,
  as_of            INTEGER NOT NULL,
  CHECK (price_units > 0 OR price_nano > 0)
);

CREATE TABLE positions (
  id              INTEGER PRIMARY KEY,
  instrument_uid  TEXT NOT NULL REFERENCES instrument_reference(instrument_uid),
  account_id      TEXT NOT NULL,                                 -- must equal the guarded bot account
  qty             INTEGER NOT NULL CHECK (qty > 0),              -- long-only; short-shaped state rejected
  avg_price_units INTEGER NOT NULL CHECK (avg_price_units >= 0),
  avg_price_nano  INTEGER NOT NULL CHECK (avg_price_nano BETWEEN 0 AND 999999999),
  opened_at       INTEGER NOT NULL,
  closed_at       INTEGER,
  source          TEXT NOT NULL CHECK (source IN ('bot','manual_adopted','managed_only')),
  exit_rules      TEXT,                                          -- JSON {hard_stop, take_profit, trail, max_holding_days}
  state           TEXT NOT NULL CHECK (state IN ('open','closed')),
  close_reason    TEXT CHECK (close_reason IN ('risk','trend','target_trailing','time','manual')),
  CHECK ((state = 'open'  AND closed_at IS NULL AND close_reason IS NULL)
      OR (state = 'closed' AND closed_at IS NOT NULL AND close_reason IS NOT NULL)),
  CHECK (avg_price_units > 0 OR avg_price_nano > 0)
);

-- 3.3 Cash, reconciliation, audit -----------------------------------------
CREATE TABLE cash_events (
  id              INTEGER PRIMARY KEY,
  account_id      TEXT NOT NULL,                                 -- guarded bot account (cash is per-account) [LAW]
  ts              INTEGER NOT NULL,
  type            TEXT NOT NULL CHECK (type IN
                    ('deposit','withdrawal','commission','tax','dividend')),
  amount_units    INTEGER NOT NULL,
  amount_nano     INTEGER NOT NULL CHECK (amount_nano BETWEEN -999999999 AND 999999999),
  currency        TEXT NOT NULL,
  ref_order_id    TEXT REFERENCES orders(order_id),
  ref_position_id INTEGER REFERENCES positions(id),
  note            TEXT,
  as_of           INTEGER NOT NULL
);  -- drives recomputation of capital/limits

CREATE TABLE reconciliations (
  id       INTEGER PRIMARY KEY,
  ts       INTEGER NOT NULL,
  kind     TEXT NOT NULL,                                        -- startup|periodic|post_restart
  result   TEXT NOT NULL CHECK (result IN ('clean','mismatch','blocked')),
  mismatch TEXT,                                                 -- JSON detail
  as_of    INTEGER NOT NULL
);

CREATE TABLE control_state (
  id         INTEGER PRIMARY KEY CHECK (id = 1),                 -- singleton row
  mode       TEXT NOT NULL CHECK (mode IN
               ('running','paused','killed','blocked_reconciliation_mismatch')),
  since_ts   INTEGER NOT NULL,
  reason     TEXT,
  updated_at INTEGER NOT NULL
);  -- persists pause/kill/blocked across restarts so kill/pause + the post-restart
    -- reconciliation gate survive a restart (TZ §7-§8); read on startup before any action.

CREATE TABLE guard_state (
  id                              INTEGER PRIMARY KEY CHECK (id = 1), -- singleton row
  last_account_id                 TEXT,                                -- previous configured bot account_id for G4 change detection
  account_id_change_confirmed_at  INTEGER,                             -- epoch-ms UTC; NULL until an account change is manually confirmed
  account_id_change_confirmed_by  TEXT,                                -- actor/channel, e.g. owner:<telegram_user_id> or local-cli
  updated_at                      INTEGER NOT NULL
);  -- owner decision 2026-06-29: persist last-run account_id in DB, not a sidecar/config key.

CREATE TABLE audit_journal (
  id          INTEGER PRIMARY KEY,                               -- append-only (see triggers)
  ts          INTEGER NOT NULL,
  account_id  TEXT,                                              -- guarded bot account (NULL for global events: pause/kill)
  event       TEXT NOT NULL,                                     -- signal_selected|proposal_created|confirm_received|
                                                                 -- order_submitted|fill|position_opened|exit|
                                                                 -- pause|resume|kill|reconciliation|...
  proposal_id TEXT REFERENCES proposals(proposal_id),
  order_id    TEXT REFERENCES orders(order_id),
  position_id INTEGER REFERENCES positions(id),
  actor       TEXT,                                              -- 'system' | 'owner:<telegram_user_id>'
  detail      TEXT                                               -- JSON
);
-- Append-only: block UPDATE/DELETE so the audit trail is tamper-evident.
CREATE TRIGGER audit_journal_no_update BEFORE UPDATE ON audit_journal
  BEGIN SELECT RAISE(ABORT, 'audit_journal is append-only'); END;
CREATE TRIGGER audit_journal_no_delete BEFORE DELETE ON audit_journal
  BEGIN SELECT RAISE(ABORT, 'audit_journal is append-only'); END;

CREATE TRIGGER proposals_selected_signal_only BEFORE INSERT ON proposals
  WHEN (SELECT decision FROM signals WHERE id = NEW.signal_id) IS NOT 'selected'
  BEGIN SELECT RAISE(ABORT, 'proposals may reference only selected signals'); END;
CREATE TRIGGER proposals_selected_signal_only_update BEFORE UPDATE OF signal_id ON proposals
  WHEN (SELECT decision FROM signals WHERE id = NEW.signal_id) IS NOT 'selected'
  BEGIN SELECT RAISE(ABORT, 'proposals may reference only selected signals'); END;
CREATE TRIGGER proposals_signal_locked_after_buy_order BEFORE UPDATE OF signal_id ON proposals
  WHEN EXISTS (SELECT 1 FROM orders o WHERE o.proposal_id = OLD.proposal_id AND o.side = 'buy')
  BEGIN SELECT RAISE(ABORT, 'proposal signal is locked after a buy order exists'); END;
CREATE TRIGGER proposals_state_locked_after_buy_order BEFORE UPDATE OF state ON proposals
  WHEN NEW.state <> 'confirmed'
   AND EXISTS (SELECT 1 FROM orders o WHERE o.proposal_id = OLD.proposal_id AND o.side = 'buy')
  BEGIN SELECT RAISE(ABORT, 'confirmed proposal is locked after a buy order exists'); END;
CREATE TRIGGER signals_decision_locked_after_buy_order BEFORE UPDATE OF decision ON signals
  WHEN NEW.decision <> 'selected'
   AND EXISTS (
    SELECT 1 FROM proposals p JOIN orders o ON o.proposal_id = p.proposal_id
    WHERE p.signal_id = OLD.id AND o.side = 'buy'
   )
  BEGIN SELECT RAISE(ABORT, 'selected signal is locked after a buy order exists'); END;
CREATE TRIGGER signals_instrument_locked_after_buy_order BEFORE UPDATE OF instrument_uid ON signals
  WHEN NEW.instrument_uid <> OLD.instrument_uid
   AND EXISTS (
    SELECT 1 FROM proposals p JOIN orders o ON o.proposal_id = p.proposal_id
    WHERE p.signal_id = OLD.id AND o.side = 'buy'
   )
  BEGIN SELECT RAISE(ABORT, 'signal instrument is locked after a buy order exists'); END;

CREATE TRIGGER orders_buy_requires_confirmed_selected_proposal BEFORE INSERT ON orders
  WHEN NEW.side = 'buy' AND NOT EXISTS (
    SELECT 1 FROM proposals p JOIN signals s ON s.id = p.signal_id
    WHERE p.proposal_id = NEW.proposal_id AND p.state = 'confirmed'
      AND s.decision = 'selected' AND s.instrument_uid = NEW.instrument_uid
  )
  BEGIN SELECT RAISE(ABORT, 'buy orders require a confirmed selected proposal'); END;
CREATE TRIGGER orders_buy_requires_confirmed_selected_proposal_update
  BEFORE UPDATE OF side, proposal_id, instrument_uid ON orders
  WHEN NEW.side = 'buy' AND NOT EXISTS (
    SELECT 1 FROM proposals p JOIN signals s ON s.id = p.signal_id
    WHERE p.proposal_id = NEW.proposal_id AND p.state = 'confirmed'
      AND s.decision = 'selected' AND s.instrument_uid = NEW.instrument_uid
  )
  BEGIN SELECT RAISE(ABORT, 'buy orders require a confirmed selected proposal'); END;
CREATE TRIGGER orders_sell_requires_open_matching_position BEFORE INSERT ON orders
  WHEN NEW.side = 'sell' AND NOT EXISTS (
    SELECT 1 FROM positions p
    WHERE p.id = NEW.position_id
      AND p.state = 'open'
      AND p.instrument_uid = NEW.instrument_uid
      AND p.account_id = NEW.account_id
      AND p.qty >= NEW.lots
  )
  BEGIN SELECT RAISE(ABORT, 'sell orders require an open matching position'); END;
CREATE TRIGGER orders_sell_requires_open_matching_position_update
  BEFORE UPDATE OF side, position_id, instrument_uid, account_id, lots ON orders
  WHEN NEW.side = 'sell' AND NOT EXISTS (
    SELECT 1 FROM positions p
    WHERE p.id = NEW.position_id
      AND p.state = 'open'
      AND p.instrument_uid = NEW.instrument_uid
      AND p.account_id = NEW.account_id
      AND p.qty >= NEW.lots
  )
  BEGIN SELECT RAISE(ABORT, 'sell orders require an open matching position'); END;

-- 3.4 Indexes (query paths) ------------------------------------------------
CREATE INDEX idx_candles_uid_ts        ON candles(instrument_uid, ts);
CREATE INDEX idx_signals_ts            ON signals(ts);
CREATE INDEX idx_signals_uid           ON signals(instrument_uid);
CREATE INDEX idx_orders_state          ON orders(state);
CREATE INDEX idx_orders_proposal       ON orders(proposal_id);
CREATE INDEX idx_positions_state       ON positions(state);
CREATE INDEX idx_positions_uid         ON positions(instrument_uid);
CREATE INDEX idx_dividends_uid_lastbuy ON dividends(instrument_uid, last_buy_date);
CREATE INDEX idx_audit_ts              ON audit_journal(ts);
CREATE INDEX idx_cash_events_ts        ON cash_events(ts);

-- At most one OPEN conflict per (instrument_uid, ts, kind): re-detection is idempotent
-- (no duplicate open rows / skip signals); a resolved row leaves the partial index so a
-- later recurrence opens a fresh row instead of reusing the closed one.
CREATE UNIQUE INDEX idx_data_conflicts_open_unique
  ON data_conflicts(instrument_uid, ts, kind) WHERE resolved = 0;
```

## 4. Schema, Producer, And Read-Path Invariants
- **Schema version fail-closed** — existing SQLite DBs with core tables must carry the current
  `PRAGMA user_version`; bootstrap rejects unversioned/stale schemas instead of using old CHECK constraints.
  There is no in-place auto-migration: a version bump (e.g. `3 → 4` when the open-conflict partial unique
  index was added) makes any pre-existing store at the old version fail closed (`SchemaError`); recreate or
  migrate it before bootstrap.
- **Frozen skip reasons** — `signals.reason` is NULL unless `decision='skipped'`; skipped rows must use one of
  the six frozen eligibility/data codes. Non-canonical reason strings are rejected by SQLite, not normalized later.
- **No impossible prices** — price/market-data/commission/dividend/tick quote pairs reject negative values
  and reject zero where a present price-like value must exist.
- **No float money** — every monetary value is a `units`/`nano` integer pair.
- **Producer no-lookahead obligation** — `candles.is_complete=1` only once the bar reflects the **final** close per
  `config.close_definition=auction_close` (owner-ratified 2026-06-29): the auction close from
  `GetClosePrices`/`OrderBook.close_price`, captured at/after 18:50 (19:00 from 2026-03-23). Ingestion code must
  assert the close source matches `close_definition` before setting `is_complete=1`; the signal `ts` is that final
  closed D1. The `d1_candle_after_evening` enum value is retained only for a future owner-approved change.
- **Idempotency** — `orders.order_id` is the non-empty client key and the PK (a retry/restart cannot create a duplicate).
- **Confirm-first entry** — proposals can reference only `signals.decision='selected'`; buy orders must
  reference a `confirmed` proposal whose signal is still selected and targets the same instrument.
- **Long-only exits** — sell orders must reference an open same-account/same-instrument position and cannot
  request more lots than held.
- **Managed registry** — `whitelist_status` CHECK exactly matches the frozen vocabulary; indices carry NULL.
- **Limit-only** — `orders.type` CHECK admits only `LIMIT`; market/bestprice can't be persisted.
- **Audit trail** — `audit_journal` is append-only (triggers) and FK-links proposal→order→position.
- **Data truth** — `data_status` is the current registry marker, while `data_conflicts.as_of/resolved_as_of`
  is the historical decision-time entry gate. The risk engine skips **entry** (never an exit) while a conflict
  was unresolved as of the decision timestamp.
- **Idempotent conflict detection** — a partial unique index keeps at most one **open** (`resolved=0`)
  `data_conflicts` row per `(instrument_uid, ts, kind)`, so re-running detection neither stacks duplicate
  conflict rows nor emits duplicate `data_conflict` skip signals; the recorded `as_of` keeps the earliest
  detection (the conservative entry-block start). Resolving a conflict frees the key, so a genuine recurrence
  opens a **new** row rather than reopening or overwriting the resolved one.
- **State-machine parity** — `orders.state` / `positions.state` / `proposals.state` enums match TZ §8;
  `control_state.mode` persists `paused`/`killed`/`blocked_reconciliation_mismatch` so they survive a restart (TZ §7-§8).
- **Account guard (row-level)** — `orders.account_id` and `cash_events.account_id` (NOT NULL) and
  `audit_journal.account_id` carry the guarded account so the order/cash/audit trail is provably scoped; the
  engine asserts `== config.account_id` at submit **and** at reconciliation [LAW].
- **Account guard (change detection)** — `guard_state` is the singleton DB home for the last-run `account_id`
  and manual change-confirmation metadata; no sidecar file/config key.

## 5. Resolved by research `whq6u1gxe` + remaining empirical checks
**Resolved (folded in above):**
- Index candle source = **MOEX ISS** (`candles.source='moex_iss'`; engine=stock, market=index, interval=24).
- Dividends from T-Invest `GetDividends`; **`dividend_net` is GROSS**; **no ex_dividend_date** → `ex_date`
  derived = `last_buy_date` + 1 trading day; the `to` request param filters on `record_date`.
- Splits / corp-actions / renames = **MOEX ISS** (no T-Invest API): `/iss/statistics/engines/stock/splits`,
  `/iss/cci/corp-actions`, `…/securities/changeover` (TCSG→T confirmed 2024-11-27); stitch on **ISIN**.
- D1 close = main-session **auction** close (`close_definition=auction_close` via GetClosePrices), owner-ratified
  2026-06-29.

**Remaining empirical (M1/M4 — do NOT block the M0 contract):**
- Are T-Invest D1 **share** candles already split-adjusted? Verify on a known split before backtest use.
- Does the evening session print into the T-Invest GetCandles D1 `close`? Empirical (snapshot 19:00 vs 23:50).
- Does a rename change the T-Invest `instrument_uid`? Confirm ISIN is the stable join key at integration.
- ISS corp-action/split endpoint coverage + anonymous availability per ticker.

## 6. Cross-references
- Spec `docs/TZ.md` §5, §5.1, §8. Frozen LAW `docs/frozen-decisions.md` (money/no-float, managed registry,
  state machine, data truth, idempotency). Config [config-and-secrets.md](config-and-secrets.md);
  taxes [tax-and-dividends.md](tax-and-dividends.md). Skills: `state-machine-discipline`, `broker-api-contract`.
