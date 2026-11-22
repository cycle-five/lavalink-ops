import pytest

from app import accounts, leases
from app.accounts import AttachLimit, DuplicateAccount, NotFound
from tests.conftest import add_idle, add_node


def attach(conn, owner="u1", label="x", now=0, expires=900, maxn=3):
    return accounts.begin_attach(conn, owner, label, b"dc", "ABCD-EFGH",
                                 "https://google.com/device", 5, expires, now, maxn)


def row(conn, a):
    return conn.execute("SELECT * FROM accounts WHERE id=?", (a,)).fetchone()


def test_attaching_account_is_not_leasable(conn, settings):
    attach(conn)
    n = add_node(conn, "n")
    assert leases.acquire(conn, n, 0, settings) is None


def test_fourth_account_is_refused(conn, box):
    for i in range(3):
        add_idle(conn, box, label=str(i))
    with pytest.raises(AttachLimit) as e:
        attach(conn)
    assert e.value.reason == "accounts"
    # removed ones do not count
    accounts.mark_removed(conn, 1, "u1", 0)
    assert attach(conn) > 0
    assert accounts.check_attach_limits(conn, "u2", 3) is None


def test_second_pending_code_is_refused(conn):
    attach(conn)
    with pytest.raises(AttachLimit) as e:
        attach(conn, label="y")
    assert e.value.reason == "pending"


def test_check_attach_limits_writes_nothing(conn):
    attach(conn)
    before = conn.total_changes
    with pytest.raises(AttachLimit):
        accounts.check_attach_limits(conn, "u1", 3)
    assert conn.total_changes == before


def test_expired_attach_is_deleted_and_frees_the_limits(conn):
    a = attach(conn, expires=900)
    assert accounts.expire_attaches(conn, 899) == 0
    assert accounts.expire_attaches(conn, 900) == 1
    assert row(conn, a) is None
    assert conn.execute("SELECT COUNT(*) FROM device_flows").fetchone()[0] == 0
    attach(conn)


def test_finish_attach_makes_it_idle_and_drops_the_flow(conn):
    a = attach(conn)
    accounts.finish_attach(conn, a, b"sealed", "g1", 50)
    r = row(conn, a)
    assert (r["state"], r["token"], r["google_id"], r["attached_at"]) == ("idle", b"sealed", "g1", 50)
    assert conn.execute("SELECT COUNT(*) FROM device_flows").fetchone()[0] == 0


def test_abandon_attach_deletes_only_attaching_rows(conn, box):
    a = attach(conn)
    idle = add_idle(conn, box, owner="u2")
    accounts.abandon_attach(conn, idle)
    accounts.abandon_attach(conn, a)
    assert row(conn, a) is None and row(conn, idle)["state"] == "idle"


def test_same_google_id_twice_is_refused(conn):
    a = attach(conn, owner="u1")
    accounts.finish_attach(conn, a, b"s", "g1", 1)
    b = attach(conn, owner="u2")
    with pytest.raises(DuplicateAccount):
        accounts.finish_attach(conn, b, b"s2", "g1", 2)
    assert row(conn, b) is None
    assert conn.execute("SELECT COUNT(*) FROM device_flows").fetchone()[0] == 0


def test_google_id_of_a_removed_account_can_be_reused(conn):
    a = attach(conn)
    accounts.finish_attach(conn, a, b"s", "g1", 1)
    accounts.mark_removed(conn, a, "u1", 2)
    b = attach(conn, owner="u2")
    accounts.finish_attach(conn, b, b"s", "g1", 3)
    assert row(conn, b)["state"] == "idle"


def test_mark_removed_ends_nothing_itself_but_heartbeat_then_says_release(conn, box, settings):
    a = add_idle(conn, box)
    n = add_node(conn, "n")
    l = leases.acquire(conn, n, 0, settings)
    sealed = accounts.mark_removed(conn, a, "u1", 5)
    assert sealed == row(conn, a)["token"] and sealed
    assert conn.execute("SELECT ended_at FROM leases").fetchone()[0] is None
    assert leases.heartbeat(conn, l.id, n, 0, [], None, 6, settings) == "release"


def test_mark_removed_on_someone_elses_account_is_not_found(conn, box):
    a = add_idle(conn, box, owner="u1")
    with pytest.raises(NotFound):
        accounts.mark_removed(conn, a, "u2", 0)
    with pytest.raises(NotFound):
        accounts.mark_removed(conn, 999, "u1", 0)
    assert row(conn, a)["state"] == "idle"


def test_mark_removed_twice_returns_none(conn, box):
    a = add_idle(conn, box)
    assert accounts.mark_removed(conn, a, "u1", 0) is not None
    assert accounts.mark_removed(conn, a, "u1", 1) is None


def test_scrub_clears_owner_label_token_and_keeps_counters(conn, box, settings):
    a = add_idle(conn, box)
    n = add_node(conn, "n")
    l = leases.acquire(conn, n, 0, settings)
    leases.release(conn, l.id, n, "rotated", None, 40, settings)
    accounts.mark_removed(conn, a, "u1", 41)
    accounts.scrub(conn, a)
    r = row(conn, a)
    assert (r["owner"], r["label"], r["token"], r["google_id"]) == (None,) * 4
    assert r["lease_count"] == 1 and r["leased_seconds"] == 40 and r["state"] == "removed"


def test_flag(conn, box):
    a = add_idle(conn, box)
    r = row(conn, a)
    assert accounts.flag(r, 0) == "green"
    assert accounts.flag(r, 1) == "amber"
    assert accounts.flag({"state": "resting"}, 0) == "amber"
    assert accounts.flag({"state": "retired"}, 5) == "red"


def test_removed_account_is_never_leased(conn, box, settings):
    a = add_idle(conn, box)
    accounts.mark_removed(conn, a, "u1", 0)
    n = add_node(conn, "n")
    assert leases.acquire(conn, n, 1, settings) is None


def test_list_for_owner_and_recent_failures(conn, box, settings):
    a = add_idle(conn, box, owner="u1")
    b = add_idle(conn, box, owner="u1", label="b")
    add_idle(conn, box, owner="u2", label="c")
    accounts.mark_removed(conn, b, "u1", 0)
    assert [r["id"] for r in accounts.list_for_owner(conn, "u1")] == [a]
    for i in range(3):
        accounts.record_failure(conn, a, "other", "check", i, settings)
    assert [f["at"] for f in accounts.recent_failures(conn, a, 2)] == [2, 1]


def test_failures_outside_the_window_do_not_count(conn, box, settings):
    a = add_idle(conn, box)
    accounts.record_failure(conn, a, "other", "check", 0, settings)
    accounts.record_failure(conn, a, "other", "check", 1, settings)
    now = 24 * 3600 + 5
    assert accounts.record_failure(conn, a, "other", "check", now, settings) == "idle"


def test_state_check_constraint_rejects_unknown_state(conn):
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO accounts (state, state_changed_at) VALUES ('bogus', 0)")


def test_settle_wakes_only_due_resting_accounts(conn, box):
    a = add_idle(conn, box, label="a")
    b = add_idle(conn, box, label="b")
    conn.execute("UPDATE accounts SET state='resting', resting_until=100 WHERE id=?", (a,))
    conn.execute("UPDATE accounts SET state='resting', resting_until=101 WHERE id=?", (b,))
    accounts.settle(conn, 100)
    assert row(conn, a)["state"] == "idle" and row(conn, a)["resting_until"] is None
    assert row(conn, b)["state"] == "resting"
