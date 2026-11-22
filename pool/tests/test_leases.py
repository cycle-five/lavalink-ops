import pytest

from app import accounts
from app.leases import acquire, expire_stale, heartbeat, release
from tests.conftest import add_idle, add_node


@pytest.fixture
def n1(conn):
    return add_node(conn, "n1")


@pytest.fixture
def n2(conn):
    return add_node(conn, "n2")


def state(conn, a):
    return conn.execute("SELECT * FROM accounts WHERE id=?", (a,)).fetchone()


def hb(conn, lease, node, now, s, **kw):
    return heartbeat(conn, lease.id, node, kw.get("pm", 0.0), kw.get("failures", []),
                     kw.get("tok"), now, s)


def test_no_account_gives_no_lease(conn, settings, n1):
    assert acquire(conn, n1, 0, settings) is None


def test_an_account_is_never_on_two_nodes(conn, box, settings, n1, n2):
    a = add_idle(conn, box)
    l1 = acquire(conn, n1, 0, settings)
    assert l1.account_id == a and acquire(conn, n2, 1, settings) is None


def test_least_recently_used_goes_first(conn, box, settings, n1, n2):
    a = add_idle(conn, box, label="a", last_released_at=100)
    b = add_idle(conn, box, label="b", last_released_at=50)
    c = add_idle(conn, box, label="c")
    got = []
    for i in range(3):
        node = n1 if i % 2 == 0 else n2
        got.append(acquire(conn, node, 200 + i, settings).account_id)
    assert got == [c, b, a]


def test_reacquire_ends_the_nodes_old_lease(conn, box, settings, n1):
    a = add_idle(conn, box, label="a")
    b = add_idle(conn, box, label="b")
    l1 = acquire(conn, n1, 0, settings)
    l2 = acquire(conn, n1, 10, settings)
    assert (l1.account_id, l2.account_id) == (a, b)
    old = conn.execute("SELECT * FROM leases WHERE id=?", (l1.id,)).fetchone()
    assert old["end_reason"] == "rotated" and old["ended_at"] == 10
    assert state(conn, a)["state"] == "idle"


def test_single_account_comes_back_to_the_same_node(conn, box, settings, n1):
    a = add_idle(conn, box)
    assert acquire(conn, n1, 0, settings).account_id == a
    assert acquire(conn, n1, 10, settings).account_id == a


def test_heartbeat_keeps_until_rotate_at(conn, box, settings, n1):
    add_idle(conn, box)
    settings = settings.model_copy(update={"pool_heartbeat_seconds": 10**6})
    l = acquire(conn, n1, 0, settings)
    assert l.rotate_at == 6 * 3600
    assert hb(conn, l, n1, l.rotate_at - 1, settings) == "keep"
    assert hb(conn, l, n1, l.rotate_at, settings) == "release"


def test_lease_hours_zero_never_rotates(conn, box, settings, n1):
    add_idle(conn, box)
    s = settings.model_copy(update={"pool_lease_hours": 0, "pool_heartbeat_seconds": 10**9})
    l = acquire(conn, n1, 0, s)
    assert l.rotate_at is None
    assert hb(conn, l, n1, 10**9, s) == "keep"


def test_heartbeat_for_another_nodes_lease_says_release_and_changes_nothing(
    conn, box, settings, n1, n2
):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    assert hb(conn, l, n2, 5, settings, pm=3.0, tok=b"x") == "release"
    row = state(conn, a)
    assert row["playing_minutes"] == 0 and row["state"] == "leased"
    assert conn.execute("SELECT last_heartbeat_at FROM leases").fetchone()[0] == 0


def test_heartbeat_unknown_lease_says_release(conn, settings, n1):
    assert heartbeat(conn, "nope", n1, 0, [], None, 0, settings) == "release"


def test_heartbeat_adds_playing_minutes_and_stores_a_new_token(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    assert hb(conn, l, n1, 30, settings, pm=2.5, tok=b"new") == "keep"
    hb(conn, l, n1, 60, settings, pm=1.0)
    row = state(conn, a)
    assert row["playing_minutes"] == 3.5 and row["token"] == b"new"
    assert conn.execute("SELECT last_heartbeat_at FROM leases").fetchone()[0] == 60


def test_missed_heartbeats_expire_the_lease_and_rest_the_account(conn, box, settings, n1, n2):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    assert expire_stale(conn, 180, settings) == 0
    assert expire_stale(conn, 181, settings) == 1
    assert conn.execute("SELECT end_reason FROM leases").fetchone()[0] == "expired"
    assert state(conn, a)["state"] == "resting"
    assert acquire(conn, n2, 700, settings) is None
    assert acquire(conn, n2, 781, settings).account_id == a
    assert hb(conn, l, n1, 782, settings) == "release"


def test_release_failed_three_times_in_a_day_rests_the_account_for_a_day(
    conn, box, settings, n1
):
    a = add_idle(conn, box)
    for i in range(3):
        l = acquire(conn, n1, i * 10, settings)
        assert l is not None
        release(conn, l.id, n1, "failed", "bot_check", i * 10 + 5, settings)
        assert state(conn, a)["state"] == ("idle" if i < 2 else "resting")
    assert state(conn, a)["resting_until"] == 25 + 24 * 3600
    assert acquire(conn, n1, 100, settings) is None
    assert acquire(conn, n1, 25 + 24 * 3600, settings).account_id == a


def test_refresh_refused_retires_and_it_is_never_leased_again(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    release(conn, l.id, n1, "failed", "refresh_refused", 5, settings)
    row = state(conn, a)
    assert row["state"] == "retired" and row["retired_reason"] == "Google refused the token"
    assert acquire(conn, n1, 10**7, settings) is None


def test_heartbeat_failures_can_retire_and_say_release(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    assert hb(conn, l, n1, 30, settings, failures=[("refresh_refused", 20)]) == "release"
    assert state(conn, a)["state"] == "retired"
    f = conn.execute("SELECT * FROM failures").fetchone()
    assert (f["kind"], f["at"], f["source"]) == ("refresh_refused", 20, "node")


def test_release_twice_is_harmless(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    release(conn, l.id, n1, "shutdown", None, 100, settings)
    release(conn, l.id, n1, "shutdown", None, 200, settings)
    row = state(conn, a)
    assert row["state"] == "idle" and row["leased_seconds"] == 100
    assert conn.execute("SELECT ended_at FROM leases").fetchone()[0] == 100


def test_leased_seconds_accumulate(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    release(conn, l.id, n1, "rotated", None, 100, settings)
    l = acquire(conn, n1, 150, settings)
    release(conn, l.id, n1, "rotated", None, 175, settings)
    row = state(conn, a)
    assert row["leased_seconds"] == 125 and row["lease_count"] == 2


# Ruling R1: ending a lease never resurrects a non-leased account.
@pytest.mark.parametrize("how", ["heartbeat", "release", "acquire", "expire"])
def test_removed_account_is_not_made_idle_when_its_lease_ends(
    conn, box, settings, n1, how
):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    accounts.mark_removed(conn, a, "u1", 5)
    if how == "heartbeat":
        assert hb(conn, l, n1, 10, settings, tok=b"zz") == "release"
        assert state(conn, a)["token"] != b"zz"
    elif how == "release":
        release(conn, l.id, n1, "rotated", None, 10, settings)
    elif how == "acquire":
        assert acquire(conn, n1, 10, settings) is None
    else:
        expire_stale(conn, 1000, settings)
    assert state(conn, a)["state"] == "removed"
    assert acquire(conn, n1, 2000, settings) is None


def test_retired_account_stays_retired_when_node_releases(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    accounts.record_failure(conn, a, "refresh_refused", "check", 5, settings)
    release(conn, l.id, n1, "shutdown", None, 10, settings)
    assert state(conn, a)["state"] == "retired"
    assert conn.execute("SELECT end_reason FROM leases").fetchone()[0] == "failed"


def test_resting_account_stays_resting_when_released(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    for i in range(3):
        accounts.record_failure(conn, a, "bot_check", "check", i, settings)
    release(conn, l.id, n1, "rotated", None, 10, settings)
    assert state(conn, a)["state"] == "resting"


def test_late_heartbeat_does_not_revive_a_stale_lease(conn, box, settings, n1):
    a = add_idle(conn, box)
    l = acquire(conn, n1, 0, settings)
    assert hb(conn, l, n1, 181, settings, pm=5.0, tok=b"late") == "release"
    lease = conn.execute("SELECT * FROM leases").fetchone()
    assert lease["end_reason"] == "expired" and lease["ended_at"] == 181
    row = state(conn, a)
    assert row["state"] == "resting" and row["resting_until"] == 781
    assert row["playing_minutes"] == 0 and row["token"] != b"late"


def test_refresh_refused_retires_a_resting_account_for_good(conn, box, settings, n1):
    a = add_idle(conn, box)
    for i in range(3):
        accounts.record_failure(conn, a, "bot_check", "check", i, settings)
    assert state(conn, a)["state"] == "resting"
    assert accounts.record_failure(conn, a, "refresh_refused", "check", 10, settings) == "retired"
    assert state(conn, a)["retired_reason"] == "Google refused the token"
    assert acquire(conn, n1, 10**7, settings) is None


def test_lease_repr_hides_the_sealed_token():
    from app.leases import Lease
    assert "SECRET" not in repr(Lease("i", 1, b"SECRET", None))
