"""Lease rules: which node holds which account, and when it must let go."""

import uuid
from dataclasses import dataclass, field

from . import accounts, db
from .config import Settings


@dataclass
class Lease:
    id: str
    account_id: int
    sealed_token: bytes = field(repr=False)
    rotate_at: int | None


def _expire_stale(conn, now, s: Settings) -> int:
    cutoff = now - 3 * s.pool_heartbeat_seconds
    stale = conn.execute(
        "SELECT account_id FROM leases WHERE ended_at IS NULL"
        " AND last_heartbeat_at < ?",
        (cutoff,),
    ).fetchall()
    until = now + s.pool_expired_lease_rest_seconds
    for r in stale:
        accounts._end_open_lease(
            conn, r["account_id"], now, "expired", "resting", until
        )
    return len(stale)


def expire_stale(conn, now, s: Settings) -> int:
    with db.tx(conn):
        return _expire_stale(conn, now, s)


def acquire(conn, node_id, now, s: Settings) -> Lease | None:
    with db.tx(conn):
        _expire_stale(conn, now, s)
        accounts._settle(conn, now)
        old = conn.execute(
            "SELECT account_id FROM leases WHERE node_id=? AND ended_at IS NULL",
            (node_id,),
        ).fetchone()
        if old:
            accounts._end_open_lease(conn, old["account_id"], now, "rotated")
        row = conn.execute(
            "SELECT id, token FROM accounts WHERE state='idle' AND token IS NOT NULL"
            " ORDER BY COALESCE(last_released_at, 0), id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        rotate_at = (
            now + int(s.pool_lease_hours * 3600) if s.pool_lease_hours > 0 else None
        )
        lease_id = uuid.uuid4().hex
        conn.execute(
            "UPDATE accounts SET state='leased', state_changed_at=?,"
            " resting_until=NULL, lease_count=lease_count+1 WHERE id=?",
            (now, row["id"]),
        )
        conn.execute(
            "INSERT INTO leases (id, account_id, node_id, started_at,"
            " last_heartbeat_at, rotate_at) VALUES (?,?,?,?,?,?)",
            (lease_id, row["id"], node_id, now, now, rotate_at),
        )
        return Lease(lease_id, row["id"], row["token"], rotate_at)


def heartbeat(
    conn, lease_id, node_id, playing_minutes, failures, new_sealed_token, now,
    s: Settings,
) -> str:
    with db.tx(conn):
        lease = conn.execute(
            "SELECT * FROM leases WHERE id=? AND node_id=? AND ended_at IS NULL",
            (lease_id, node_id),
        ).fetchone()
        if lease is None:
            return "release"
        aid = lease["account_id"]
        if lease["last_heartbeat_at"] < now - 3 * s.pool_heartbeat_seconds:
            # Already stale: a late heartbeat must not revive it.
            accounts._end_open_lease(
                conn, aid, now, "expired", "resting",
                now + s.pool_expired_lease_rest_seconds,
            )
            return "release"
        conn.execute(
            "UPDATE leases SET last_heartbeat_at=? WHERE id=?", (now, lease_id)
        )
        conn.execute(
            "UPDATE accounts SET playing_minutes = playing_minutes + ? WHERE id=?",
            (playing_minutes, aid),
        )
        if new_sealed_token is not None:
            # Only while still leased: never put a token back on a removed account.
            conn.execute(
                "UPDATE accounts SET token=? WHERE id=? AND state='leased'",
                (new_sealed_token, aid),
            )
        for kind, at in failures:  # (kind, unix time the node saw it)
            accounts._record_failure(conn, aid, kind, "node", now, s, at=at)
        state = conn.execute(
            "SELECT state FROM accounts WHERE id=?", (aid,)
        ).fetchone()["state"]
        if state != "leased":
            return "release"
        if lease["rotate_at"] is not None and now >= lease["rotate_at"]:
            return "release"
        return "keep"


def release(conn, lease_id, node_id, reason, kind, now, s: Settings) -> None:
    if reason not in ("rotated", "shutdown", "failed"):
        raise ValueError("bad release reason")
    with db.tx(conn):
        lease = conn.execute(
            "SELECT account_id FROM leases WHERE id=? AND node_id=?"
            " AND ended_at IS NULL",
            (lease_id, node_id),
        ).fetchone()
        if lease is None:
            return
        aid = lease["account_id"]
        if reason == "failed":
            accounts._record_failure(conn, aid, kind or "other", "node", now, s)
        # If record_failure retired/rested the account it already ended the
        # lease; otherwise end it now (account back to idle if still leased).
        accounts._end_open_lease(conn, aid, now, reason)
