"""Node bearer tokens. Only the SHA-256 of a token is stored."""

import hashlib
import hmac
import secrets
import sqlite3


class DuplicateNode(Exception):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(conn, name: str, now: int) -> str:
    """Register a node and return its bearer token (shown once, never stored)."""
    token = secrets.token_urlsafe(32)
    try:
        conn.execute(
            "INSERT INTO nodes (name, token_hash, created_at) VALUES (?,?,?)",
            (name, _hash(token), now),
        )
    except sqlite3.IntegrityError:
        raise DuplicateNode(name) from None
    return token


def authenticate(conn, bearer: str) -> int | None:
    """Node id for a valid, unrevoked token, else None.

    Compares against every live node's hash in constant time per comparison,
    without short-circuiting on the first match.
    """
    digest = _hash(bearer or "")
    found = None
    for row in conn.execute(
        "SELECT id, token_hash FROM nodes WHERE revoked_at IS NULL"
    ):
        if hmac.compare_digest(row["token_hash"], digest):
            found = row["id"]
    return found


def revoke(conn, name: str, now: int) -> bool:
    cur = conn.execute(
        "UPDATE nodes SET revoked_at=? WHERE name=? AND revoked_at IS NULL",
        (now, name),
    )
    return cur.rowcount > 0


def list_all(conn) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT id, name, created_at, revoked_at FROM nodes ORDER BY id"
        )
    ]
