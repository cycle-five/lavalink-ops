"""Account state machine. Plain functions over a sqlite3 connection.

States: attaching, idle, leased, resting, retired, removed.
Public writers open one ``db.tx``; ``_helpers`` are transaction-free so
``leases`` can compose them inside its own transaction (``tx`` is not
re-entrant). No function here logs or formats a token.
"""

import sqlite3

from . import db
from .config import Settings


class AttachLimit(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DuplicateAccount(Exception):
    pass


class NotFound(Exception):
    pass


def _set_state(conn, account_id, state, now, resting_until=None, retired_reason=None):
    conn.execute(
        "UPDATE accounts SET state=?, state_changed_at=?, resting_until=?,"
        " retired_reason=COALESCE(?, retired_reason) WHERE id=?",
        (state, now, resting_until, retired_reason, account_id),
    )


def _end_open_lease(conn, account_id, now, reason, to_state="idle", resting_until=None):
    """End the account's open lease, if any.

    The account moves to ``to_state`` only if it is still ``leased``: a
    removed, retired or resting account stays as it is (never resurrected).
    """
    lease = conn.execute(
        "SELECT id, started_at FROM leases WHERE account_id=? AND ended_at IS NULL",
        (account_id,),
    ).fetchone()
    if lease is None:
        return False
    conn.execute(
        "UPDATE leases SET ended_at=?, end_reason=? WHERE id=?",
        (now, reason, lease["id"]),
    )
    conn.execute(
        "UPDATE accounts SET leased_seconds = leased_seconds + ?,"
        " last_released_at=? WHERE id=?",
        (max(0, now - lease["started_at"]), now, account_id),
    )
    conn.execute(
        "UPDATE accounts SET state=?, state_changed_at=?, resting_until=?"
        " WHERE id=? AND state='leased'",
        (to_state, now, resting_until, account_id),
    )
    return True


def check_attach_limits(conn, owner: str, max_accounts: int) -> None:
    """Raise AttachLimit without writing anything."""
    n = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE owner=? AND state != 'removed'", (owner,)
    ).fetchone()[0]
    if n >= max_accounts:
        raise AttachLimit("accounts")
    pending = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE owner=? AND state='attaching'", (owner,)
    ).fetchone()[0]
    if pending:
        raise AttachLimit("pending")


def begin_attach(
    conn, owner, label, device_code, user_code, verification_url,
    interval, expires_at, now, max_accounts,
) -> int:
    with db.tx(conn):
        check_attach_limits(conn, owner, max_accounts)
        cur = conn.execute(
            "INSERT INTO accounts (owner, label, state, state_changed_at)"
            " VALUES (?, ?, 'attaching', ?)",
            (owner, label, now),
        )
        account_id = cur.lastrowid
        conn.execute(
            "INSERT INTO device_flows (account_id, device_code, user_code,"
            " verification_url, interval, expires_at) VALUES (?,?,?,?,?,?)",
            (account_id, device_code, user_code, verification_url, interval, expires_at),
        )
    return account_id


def finish_attach(conn, account_id, sealed_token, google_id, now) -> None:
    duplicate = False
    with db.tx(conn):
        row = conn.execute(
            "SELECT state FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if row is None or row["state"] != "attaching":
            raise NotFound()
        if google_id is not None and conn.execute(
            "SELECT 1 FROM accounts WHERE google_id=? AND state != 'removed'"
            " AND id != ?",
            (google_id, account_id),
        ).fetchone():
            conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
            duplicate = True
        else:
            conn.execute(
                "UPDATE accounts SET state='idle', token=?, google_id=?,"
                " attached_at=?, state_changed_at=? WHERE id=?",
                (sealed_token, google_id, now, now, account_id),
            )
            conn.execute("DELETE FROM device_flows WHERE account_id=?", (account_id,))
    # Raised after the commit so the deletion of the attaching row sticks.
    if duplicate:
        raise DuplicateAccount()


def abandon_attach(conn, account_id) -> None:
    with db.tx(conn):
        conn.execute(
            "DELETE FROM accounts WHERE id=? AND state='attaching'", (account_id,)
        )


def expire_attaches(conn, now) -> int:
    with db.tx(conn):
        cur = conn.execute(
            "DELETE FROM accounts WHERE state='attaching' AND id IN"
            " (SELECT account_id FROM device_flows WHERE expires_at <= ?)",
            (now,),
        )
        return cur.rowcount


def _settle(conn, now) -> None:
    conn.execute(
        "UPDATE accounts SET state='idle', state_changed_at=?, resting_until=NULL"
        " WHERE state='resting' AND resting_until <= ?",
        (now, now),
    )


def settle(conn, now) -> None:
    with db.tx(conn):
        _settle(conn, now)


def _record_failure(
    conn, account_id, kind, source, now, s: Settings, at: int | None = None
) -> str:
    row = conn.execute(
        "SELECT state FROM accounts WHERE id=?", (account_id,)
    ).fetchone()
    if row is None:
        raise NotFound()
    conn.execute(
        "INSERT INTO failures (account_id, kind, at, source) VALUES (?,?,?,?)",
        (account_id, kind, now if at is None else min(at, now), source),
    )
    state = row["state"]
    if state not in ("idle", "leased", "resting"):
        return state
    if kind == "refresh_refused":
        _set_state(conn, account_id, "retired", now,
                   retired_reason="Google refused the token")
        state = "retired"
    elif state == "resting":
        return state
    else:
        since = now - int(s.pool_strike_window_hours * 3600)
        n = conn.execute(
            "SELECT COUNT(*) FROM failures WHERE account_id=? AND at >= ?",
            (account_id, since),
        ).fetchone()[0]
        if n < s.pool_strikes:
            return state
        until = now + int(s.pool_rest_hours * 3600)
        _set_state(conn, account_id, "resting", now, resting_until=until)
        state = "resting"
    _end_open_lease(conn, account_id, now, "failed")
    return state


def record_failure(conn, account_id, kind, source, now, s: Settings) -> str:
    with db.tx(conn):
        return _record_failure(conn, account_id, kind, source, now, s)


def mark_removed(conn, account_id, owner, now):
    with db.tx(conn):
        row = conn.execute(
            "SELECT owner, state, token FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if row is None or row["owner"] != owner:
            raise NotFound()
        if row["state"] == "removed":
            return None
        _set_state(conn, account_id, "removed", now)
        conn.execute("DELETE FROM device_flows WHERE account_id=?", (account_id,))
        return row["token"]


def scrub(conn, account_id) -> None:
    with db.tx(conn):
        conn.execute(
            "UPDATE accounts SET owner=NULL, label=NULL, token=NULL, google_id=NULL"
            " WHERE id=?",
            (account_id,),
        )


def list_for_owner(conn, owner) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM accounts WHERE owner=? AND state != 'removed' ORDER BY id",
        (owner,),
    ).fetchall()


def recent_failures(conn, account_id, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM failures WHERE account_id=? ORDER BY at DESC, id DESC LIMIT ?",
        (account_id, limit),
    ).fetchall()


def flag(row, failures_last_7d: int) -> str:
    if row["state"] == "retired":
        return "red"
    if row["state"] == "resting" or failures_last_7d > 0:
        return "amber"
    return "green"
