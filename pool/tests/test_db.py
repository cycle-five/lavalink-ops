import sqlite3

import pytest

from app.db import tx


def _account(conn, n=1):
    conn.execute(
        "INSERT INTO accounts (id, state, state_changed_at) VALUES (?, 'active', 0)", (n,)
    )


def _node(conn, n=1):
    conn.execute(
        "INSERT INTO nodes (id, name, token_hash, created_at) VALUES (?, ?, 'h', 0)",
        (n, f"node{n}"),
    )


def _lease(conn, lease_id, account, node):
    conn.execute(
        "INSERT INTO leases (id, account_id, node_id, started_at, last_heartbeat_at)"
        " VALUES (?, ?, ?, 0, 0)",
        (lease_id, account, node),
    )


def test_schema_has_every_table(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"accounts", "device_flows", "failures", "nodes", "leases"} <= names


def test_connection_settings(conn):
    assert conn.row_factory is sqlite3.Row
    assert conn.isolation_level is None
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_one_open_lease_per_account(conn):
    _account(conn)
    _node(conn, 1)
    _node(conn, 2)
    _lease(conn, "a", 1, 1)
    with pytest.raises(sqlite3.IntegrityError):
        _lease(conn, "b", 1, 2)
    conn.execute("UPDATE leases SET ended_at = 1, end_reason = 'x' WHERE id = 'a'")
    _lease(conn, "b", 1, 2)


def test_one_open_lease_per_node(conn):
    _account(conn, 1)
    _account(conn, 2)
    _node(conn)
    _lease(conn, "a", 1, 1)
    with pytest.raises(sqlite3.IntegrityError):
        _lease(conn, "b", 2, 1)
    conn.execute("UPDATE leases SET ended_at = 1, end_reason = 'x' WHERE id = 'a'")
    _lease(conn, "b", 2, 1)


def test_tx_rolls_back_on_error(conn):
    with pytest.raises(RuntimeError):
        with tx(conn):
            _account(conn)
            raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_tx_commits(conn):
    with tx(conn):
        _account(conn)
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_deleting_an_account_cascades_to_flows_and_failures(conn):
    _account(conn)
    conn.execute(
        "INSERT INTO device_flows VALUES (1, x'00', 'ABC', 'http://v', 5, 100)"
    )
    conn.execute("INSERT INTO failures (account_id, kind, at, source) VALUES (1, 'k', 0, 'node')")
    conn.execute("DELETE FROM accounts WHERE id = 1")
    assert conn.execute("SELECT COUNT(*) FROM device_flows").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
