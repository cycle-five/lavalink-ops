import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    owner TEXT,
    label TEXT,
    state TEXT NOT NULL CHECK (state IN
        ('attaching','idle','leased','resting','retired','removed')),
    token BLOB,
    google_id TEXT,
    attached_at INTEGER,
    state_changed_at INTEGER NOT NULL,
    resting_until INTEGER,
    last_check_ok_at INTEGER,
    last_released_at INTEGER,
    retired_reason TEXT,
    lease_count INTEGER NOT NULL DEFAULT 0,
    leased_seconds INTEGER NOT NULL DEFAULT 0,
    playing_minutes REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS device_flows (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    device_code BLOB NOT NULL,
    user_code TEXT NOT NULL,
    verification_url TEXT NOT NULL,
    interval INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    at INTEGER NOT NULL,
    source TEXT NOT NULL  -- 'node' or 'check'
);

CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    revoked_at INTEGER
);

CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    node_id INTEGER NOT NULL REFERENCES nodes(id),
    started_at INTEGER NOT NULL,
    last_heartbeat_at INTEGER NOT NULL,
    rotate_at INTEGER,
    ended_at INTEGER,
    end_reason TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_lease_per_account
    ON leases(account_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_open_lease_per_node
    ON leases(node_id) WHERE ended_at IS NULL;
"""


def connect(
    path: str, check_same_thread: bool = True, create_schema: bool = True
) -> sqlite3.Connection:
    """Open the database, creating the schema.

    Autocommit (``isolation_level=None``): transactions are explicit via ``tx``.
    ``check_same_thread=False`` is for the per-request connections of the web
    apps, which a sync dependency and a sync route may touch from different
    threadpool threads (never concurrently).
    """
    conn = sqlite3.connect(
        path, isolation_level=None, check_same_thread=check_same_thread
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    if create_schema:
        conn.executescript(SCHEMA)
    return conn


@contextmanager
def tx(conn: sqlite3.Connection):
    """``BEGIN IMMEDIATE`` ... ``COMMIT``, or ``ROLLBACK`` if the body raises."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
