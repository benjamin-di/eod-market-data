"""SQLite schema contract (`STRICT`, `WITHOUT ROWID`, `user_version`, views)."""

from __future__ import annotations

import sqlite3

from .models import SnapshotError

APPLICATION_ID = 0x454F444D  # ASCII "EODM"
SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS instruments (
    instrument_id TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    price_unit    TEXT NOT NULL CHECK (price_unit IN ('currency', 'pct_of_par', 'yield_pct', 'index')),
    currency      TEXT NOT NULL DEFAULT '',
    mic           TEXT,
    name          TEXT NOT NULL DEFAULT '',
    meta_json     TEXT NOT NULL DEFAULT '{}'
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS identifiers (
    instrument_id TEXT NOT NULL,
    scheme        TEXT NOT NULL,
    valid_from    TEXT NOT NULL,
    value         TEXT NOT NULL,
    config_json   TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (instrument_id, scheme, valid_from),
    FOREIGN KEY (instrument_id) REFERENCES instruments(instrument_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_identifiers_scheme_val
    ON identifiers(scheme, value);

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source         TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL CHECK (status IN ('ok', 'failed'))
) STRICT;

CREATE TABLE IF NOT EXISTS eod_bars (
    instrument_id TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    provider      TEXT NOT NULL,
    open          REAL CHECK (open IS NULL OR open > 0),
    high          REAL CHECK (high IS NULL OR high > 0),
    low           REAL CHECK (low IS NULL OR low > 0),
    close         REAL NOT NULL CHECK (close > 0),
    volume        REAL CHECK (volume IS NULL OR volume >= 0),
    basis         TEXT NOT NULL CHECK (basis IN ('unadjusted', 'split_adjusted')),
    is_final      INTEGER NOT NULL DEFAULT 1 CHECK (is_final IN (0, 1)),
    run_id        INTEGER NOT NULL,
    PRIMARY KEY (instrument_id, trade_date, provider),
    FOREIGN KEY (run_id) REFERENCES ingest_runs(run_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_eod_bars_inst_prov_date
    ON eod_bars(instrument_id, provider, trade_date);

CREATE INDEX IF NOT EXISTS idx_eod_bars_prov_date
    ON eod_bars(provider, trade_date);

CREATE TABLE IF NOT EXISTS eod_points (
    series_id  TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    provider   TEXT NOT NULL,
    field      TEXT NOT NULL CHECK (field IN (
        'fx_rate', 'yield_pct', 'clean_price_pct', 'nav',
        'market_cap', 'shares_outstanding', 'ytm_pct'
    )),
    value      REAL NOT NULL,
    is_final   INTEGER NOT NULL DEFAULT 1 CHECK (is_final IN (0, 1)),
    run_id     INTEGER NOT NULL,
    PRIMARY KEY (series_id, trade_date, provider, field),
    FOREIGN KEY (run_id) REFERENCES ingest_runs(run_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_eod_points_field_date
    ON eod_points(field, trade_date);

CREATE TABLE IF NOT EXISTS corporate_actions (
    instrument_id TEXT NOT NULL,
    action_date   TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('split', 'dividend')),
    provider      TEXT NOT NULL,
    ratio_num     INTEGER CHECK (ratio_num IS NULL OR ratio_num > 0),
    ratio_den     INTEGER CHECK (ratio_den IS NULL OR ratio_den > 0),
    amount        REAL CHECK (amount IS NULL OR amount > 0),
    currency      TEXT NOT NULL DEFAULT '',
    unit_basis    TEXT NOT NULL CHECK (unit_basis IN ('as_traded', 'split_adjusted')),
    pay_date      TEXT,
    status        TEXT NOT NULL DEFAULT 'effective' CHECK (status IN ('announced', 'effective', 'cancelled')),
    run_id        INTEGER NOT NULL,
    PRIMARY KEY (instrument_id, action_date, kind, provider),
    FOREIGN KEY (run_id) REFERENCES ingest_runs(run_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_actions_inst_date
    ON corporate_actions(instrument_id, action_date);

CREATE TABLE IF NOT EXISTS source_policy (
    scope          TEXT PRIMARY KEY,
    providers_json TEXT NOT NULL
) STRICT, WITHOUT ROWID;

CREATE VIEW IF NOT EXISTS fx_rates AS
SELECT
    series_id,
    trade_date,
    provider,
    value AS rate,
    is_final,
    run_id
FROM eod_points
WHERE field = 'fx_rate';

CREATE VIEW IF NOT EXISTS yield_curves AS
SELECT
    series_id,
    trade_date,
    provider,
    value AS yield_pct,
    is_final,
    run_id
FROM eod_points
WHERE field = 'yield_pct';
"""

# Operational state, not part of the versioned data contract: created on write-open, ignored by older
# readers, and optional for new ones, so releases on either side of 0.12 share a database.
SOURCE_HEALTH_SQL = """
CREATE TABLE IF NOT EXISTS source_health (
    source               TEXT PRIMARY KEY,
    last_attempt_at      TEXT NOT NULL,
    last_success_at      TEXT,
    last_error_at        TEXT,
    last_error_code      TEXT NOT NULL DEFAULT '',
    last_error           TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    backfilled_from      TEXT
) STRICT, WITHOUT ROWID
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Initialize or verify the SQLite schema version and application_id."""
    _ensure_versioned_schema(conn)
    conn.execute(SOURCE_HEALTH_SQL)
    conn.commit()


def _ensure_versioned_schema(conn: sqlite3.Connection) -> None:
    app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version == 0 and app_id == 0:
        conn.executescript(SCHEMA_SQL)
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
        return
    if app_id != APPLICATION_ID:
        raise SnapshotError(f"Database application_id 0x{app_id:08X} does not match eod-market-data")
    if version > SCHEMA_VERSION:
        raise SnapshotError(f"Database schema version {version} is newer than supported {SCHEMA_VERSION}")
    if version < SCHEMA_VERSION:
        # Forward-only migrations live here when SCHEMA_VERSION advances.
        conn.executescript(SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()


def verify_readable_schema(conn: sqlite3.Connection) -> None:
    """Validate an already-open read-only connection has a compatible schema."""
    try:
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        raise SnapshotError(f"Unable to read database header: {exc}") from exc
    if app_id != APPLICATION_ID or version == 0:
        raise SnapshotError("Database is not an initialized eod-market-data store")
    if version > SCHEMA_VERSION:
        raise SnapshotError(f"Database schema version {version} is newer than supported {SCHEMA_VERSION}")
