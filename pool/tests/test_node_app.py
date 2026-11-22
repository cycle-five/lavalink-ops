import logging

import pytest
from fastapi.testclient import TestClient

from app import clock, db, deps, nodes
from app.config import get_settings
from app.crypto import TokenBox
from app.node_app import app
from tests.conftest import add_idle

NOW = 1_000_000
ROUTES = [
    ("POST", "/api/node/lease", None),
    ("POST", "/api/node/lease/x/heartbeat", {"playing_minutes": 0, "failures": []}),
    ("POST", "/api/node/lease/x/release", {"reason": "rotated"}),
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "p.db")
    seed = db.connect(path)
    box = TokenBox(get_settings().pool_token_key)
    deps.set_conn_factory(lambda: db.connect(path, check_same_thread=False, create_schema=False))
    deps.set_box(box)
    monkeypatch.setattr(clock, "now", lambda: NOW)
    tok_a = nodes.create(seed, "a", NOW)
    tok_b = nodes.create(seed, "b", NOW)

    class E:
        pass

    e = E()
    e.conn, e.box, e.tok_a, e.tok_b = seed, box, tok_a, tok_b
    e.client = TestClient(app)
    e.h = lambda t: {"Authorization": f"Bearer {t}"}
    e.set_now = lambda n: monkeypatch.setattr(clock, "now", lambda: n)
    yield e
    deps.reset()
    seed.close()


def lease(e, tok=None):
    return e.client.post("/api/node/lease", headers=e.h(tok or e.tok_a))


def test_no_bearer_is_401_on_every_route(env):
    for method, url, body in ROUTES:
        r = env.client.request(method, url, json=body)
        assert r.status_code == 401, url
        r = env.client.request(
            method, url, json=body, headers={"Authorization": "Bearer nope"}
        )
        assert r.status_code == 401, url
        r = env.client.request(
            method, url, json=body, headers={"Authorization": f"Basic {env.tok_a}"}
        )
        assert r.status_code == 401, url


def test_healthz_needs_no_auth(env):
    r = env.client.get("/api/node/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_revoked_node_is_401(env):
    nodes.revoke(env.conn, "a", NOW)
    assert lease(env).status_code == 401


def test_lease_returns_the_token_once_decrypted(env):
    add_idle(env.conn, env.box, label="x", now=NOW)
    r = lease(env)
    assert r.status_code == 200
    body = r.json()
    assert body["refresh_token"] == "rt-x"
    assert body["heartbeat_seconds"] == get_settings().pool_heartbeat_seconds
    assert body["rotate_at"] == NOW + int(get_settings().pool_lease_hours * 3600)
    assert body["lease_id"]


def test_lease_with_empty_pool_is_204(env):
    r = lease(env)
    assert r.status_code == 204 and r.content == b""


def test_second_node_gets_204_while_the_first_holds_the_only_account(env):
    add_idle(env.conn, env.box, now=NOW)
    assert lease(env, env.tok_a).status_code == 200
    assert lease(env, env.tok_b).status_code == 204


def hb(e, lease_id, tok=None, **body):
    body.setdefault("playing_minutes", 1.0)
    body.setdefault("failures", [])
    return e.client.post(
        f"/api/node/lease/{lease_id}/heartbeat", json=body, headers=e.h(tok or e.tok_a)
    )


def test_heartbeat_keep_then_release_after_rotate_at(env):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    env.set_now(NOW + 60)
    r = hb(env, body["lease_id"])
    assert r.status_code == 200 and r.json() == {"action": "keep"}
    env.set_now(body["rotate_at"] + 1)
    # keep the lease fresh so staleness does not preempt rotation
    env.conn.execute("UPDATE leases SET last_heartbeat_at=?", (body["rotate_at"],))
    assert hb(env, body["lease_id"]).json() == {"action": "release"}


def test_heartbeat_reports_failures_and_three_rest_the_account(env):
    aid = add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    f = [{"kind": "bot_check", "at": NOW - 5}] * 3
    r = hb(env, body["lease_id"], failures=f)
    assert r.json() == {"action": "release"}
    row = env.conn.execute("SELECT state FROM accounts WHERE id=?", (aid,)).fetchone()
    assert row["state"] == "resting"
    assert env.conn.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 3


@pytest.mark.parametrize(
    "sent,stored",
    [
        ("refresh_refused", "refresh_refused"),
        ("login_required", "login_required"),
        ("bot_check", "bot_check"),
        ("other", "other"),
        ("rate_limited", "other"),
        ("auth_failed", "other"),
    ],
)
def test_heartbeat_failure_kinds(env, sent, stored):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    hb(env, body["lease_id"], failures=[{"kind": sent, "at": NOW}])
    assert env.conn.execute("SELECT kind FROM failures").fetchone()["kind"] == stored


@pytest.mark.parametrize(
    "sent,stored",
    [
        ("login_required", "login_required"),
        ("bot_check", "bot_check"),
        ("other", "other"),
        ("rate_limited", "other"),
        ("auth_failed", "other"),
    ],
)
def test_release_failure_kinds(env, sent, stored):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    env.client.post(
        f"/api/node/lease/{body['lease_id']}/release",
        json={"reason": "failed", "kind": sent},
        headers=env.h(env.tok_a),
    )
    assert env.conn.execute("SELECT kind FROM failures").fetchone()["kind"] == stored


def test_lease_response_is_no_store(env):
    add_idle(env.conn, env.box, now=NOW)
    assert lease(env).headers["cache-control"] == "no-store"


def test_unknown_failure_kind_is_stored_as_other(env):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    hb(env, body["lease_id"], failures=[{"kind": "zzz", "at": NOW}])
    assert env.conn.execute("SELECT kind FROM failures").fetchone()["kind"] == "other"


def test_heartbeat_with_a_new_refresh_token_replaces_the_stored_one(env):
    aid = add_idle(env.conn, env.box, label="x", now=NOW)
    body = lease(env).json()
    hb(env, body["lease_id"], refresh_token="rt-new")
    blob = env.conn.execute("SELECT token FROM accounts WHERE id=?", (aid,)).fetchone()[
        "token"
    ]
    assert env.box.open(blob).reveal() == "rt-new"


@pytest.mark.parametrize("minutes", [-1, 1e9])
def test_heartbeat_rejects_absurd_playing_minutes(env, minutes):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    assert hb(env, body["lease_id"], playing_minutes=minutes).status_code == 422


def test_heartbeat_accepts_many_players(env):
    add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    assert hb(env, body["lease_id"], playing_minutes=500.0).status_code == 200


def test_release_failed_refresh_refused_retires(env):
    aid = add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    r = env.client.post(
        f"/api/node/lease/{body['lease_id']}/release",
        json={"reason": "failed", "kind": "refresh_refused"},
        headers=env.h(env.tok_a),
    )
    assert r.status_code == 204
    st = env.conn.execute("SELECT state FROM accounts WHERE id=?", (aid,)).fetchone()
    assert st["state"] == "retired"


def test_release_rotated_returns_account_to_idle(env):
    aid = add_idle(env.conn, env.box, now=NOW)
    body = lease(env).json()
    r = env.client.post(
        f"/api/node/lease/{body['lease_id']}/release",
        json={"reason": "rotated"},
        headers=env.h(env.tok_a),
    )
    assert r.status_code == 204
    st = env.conn.execute("SELECT state FROM accounts WHERE id=?", (aid,)).fetchone()
    assert st["state"] == "idle"


def test_another_nodes_lease_id_gets_release_and_no_change(env):
    aid = add_idle(env.conn, env.box, now=NOW)
    body = lease(env, env.tok_a).json()
    r = hb(env, body["lease_id"], tok=env.tok_b, refresh_token="rt-evil")
    assert r.json() == {"action": "release"}
    r = env.client.post(
        f"/api/node/lease/{body['lease_id']}/release",
        json={"reason": "failed", "kind": "refresh_refused"},
        headers=env.h(env.tok_b),
    )
    assert r.status_code == 204
    row = env.conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    assert row["state"] == "leased"
    assert env.box.open(row["token"]).reveal() == "rt-a"
    assert env.conn.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0


def test_unknown_lease_id_is_release(env):
    assert hb(env, "nope").json() == {"action": "release"}


def test_bad_release_reason_is_422(env):
    r = env.client.post(
        "/api/node/lease/x/release", json={"reason": "bored"}, headers=env.h(env.tok_a)
    )
    assert r.status_code == 422


def test_no_response_body_or_log_record_contains_a_token_except_the_lease(
    env, caplog
):
    caplog.set_level(logging.DEBUG)
    add_idle(env.conn, env.box, label="x", now=NOW)
    bodies = []
    r = lease(env)
    assert "rt-x" in r.text
    lid = r.json()["lease_id"]
    secret = "rt-secret-new"
    bodies.append(hb(env, lid, refresh_token=secret).text)
    # a malformed body that includes the token must not be echoed in the 422
    bad = hb(env, lid, refresh_token=secret, playing_minutes="not-a-number")
    assert bad.status_code == 422
    bodies.append(bad.text)
    long_secret = "rt-" + "z" * 5000  # invalid field that holds the token itself
    bad = hb(env, lid, refresh_token=long_secret)
    assert bad.status_code == 422
    assert long_secret not in bad.text
    bad = hb(env, lid, refresh_token=secret, playing_minutes=-5)
    bodies.append(bad.text)
    bodies.append(
        env.client.post(
            f"/api/node/lease/{lid}/release",
            json={"reason": "failed", "kind": "rt-secret-new"},
            headers=env.h(env.tok_a),
        ).text
    )
    bodies.append(hb(env, "nope", refresh_token=secret).text)
    for b in bodies:
        assert secret not in b and "rt-x" not in b
    logs = caplog.text
    for s in (secret, "rt-x", env.tok_a, env.tok_b):
        assert s not in logs
