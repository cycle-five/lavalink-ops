"""Tests for the pool client: one MockTransport plays both the pool and
Lavalink and records every request. Nothing touches the network."""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.config import Settings
from app.services import log_watcher, pool_client
from app.services.pool_client import PoolClient

POOL = "http://pool.test"
LAVA = "http://lava.test"
TOKEN_A = "1//refresh-token-AAAA-secret"
TOKEN_B = "1//refresh-token-BBBB-secret"


def lease_body(token=TOKEN_A, lease_id="L1"):
    return {"lease_id": lease_id, "refresh_token": token,
            "heartbeat_seconds": 60, "rotate_at": 1_900_000_000}


class World:
    """Scripted pool + Lavalink. Queues are consumed per route; the last
    entry repeats so a test only scripts what changes."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.lease: list = [httpx.Response(200, json=lease_body())]
        self.heartbeat: list = [httpx.Response(200, json={"action": "keep"})]
        self.release: list = [httpx.Response(204)]
        self.plugin_get: list = [httpx.Response(200, json={"refreshToken": TOKEN_A})]
        self.stats = {"playingPlayers": 0}
        self.lavalink_down = False
        self.pool_exc: Exception | None = None

    def _next(self, q):
        r = q[0] if len(q) == 1 else q.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.startswith(POOL):
            if self.pool_exc:
                raise self.pool_exc
            path = request.url.path
            if path == "/api/node/lease":
                return self._next(self.lease)
            if path.endswith("/heartbeat"):
                return self._next(self.heartbeat)
            if path.endswith("/release"):
                return self._next(self.release)
        if url.startswith(LAVA):
            if self.lavalink_down:
                raise httpx.ConnectError("down")
            if request.url.path == "/youtube":
                if request.method == "GET":
                    return self._next(self.plugin_get)
                return httpx.Response(200, json={})
            if request.url.path == "/v4/stats":
                return httpx.Response(200, json=self.stats)
        return httpx.Response(404)

    def pushes(self):
        return [json.loads(r.content) for r in self.requests
                if r.method == "POST" and str(r.url) == f"{LAVA}/youtube"]

    def calls(self, suffix):
        return [r for r in self.requests if r.method == "POST" and r.url.path.endswith(suffix)]

    def heartbeats(self):
        return [json.loads(r.content) for r in self.calls("/heartbeat")]

    def lease_calls(self):
        return [r for r in self.requests if r.url.path == "/api/node/lease"]


@pytest.fixture
def world():
    w = World()
    client = httpx.AsyncClient(transport=httpx.MockTransport(w.handler))
    settings = MagicMock()
    settings.pool_url = POOL
    settings.pool_node_token = "node-secret"
    settings.lavalink_url = LAVA
    settings.lavalink_password = "lava-pass"
    log_watcher.POOL_FAILURES.clear()
    with patch.object(pool_client, "get_http_client", return_value=client), \
         patch.object(pool_client, "get_settings", return_value=settings), \
         patch("app.services.lavalink.get_http_client", return_value=client), \
         patch("app.services.lavalink.get_settings", return_value=settings):
        yield w
    log_watcher.POOL_FAILURES.clear()


def test_pool_disabled_by_default(monkeypatch):
    monkeypatch.delenv("POOL_URL", raising=False)
    monkeypatch.delenv("POOL_NODE_TOKEN", raising=False)
    assert Settings(_env_file=None).pool_enabled is False
    assert Settings(_env_file=None, pool_url="http://p").pool_enabled is False
    assert Settings(_env_file=None, pool_url="http://p", pool_node_token="t").pool_enabled is True


@pytest.mark.asyncio
async def test_first_tick_leases_and_pushes_the_token(world):
    c = PoolClient()
    await c.tick()
    assert c.lease_id == "L1" and c.connected and c.rotate_at == 1_900_000_000
    assert world.pushes() == [{"refreshToken": TOKEN_A, "skipInitialization": True}]
    lease = world.lease_calls()[0]
    assert lease.headers["Authorization"] == "Bearer node-secret"
    push = [r for r in world.requests if r.method == "POST" and r.url.path == "/youtube"][0]
    assert push.headers["Authorization"] == "lava-pass"


@pytest.mark.asyncio
async def test_empty_pool_leaves_the_node_signed_out_and_retries_next_tick(world):
    world.lease = [httpx.Response(204)]
    c = PoolClient()
    await c.tick()
    await c.tick()
    assert c.lease_id is None and c.connected
    assert world.pushes() == []  # nothing to sign out of
    assert len(world.lease_calls()) == 2


@pytest.mark.asyncio
async def test_heartbeat_reports_playing_minutes_from_stats(world):
    world.stats = {"playingPlayers": 3}
    c = PoolClient()
    await c.tick()
    await c.tick()
    assert world.heartbeats()[0]["playing_minutes"] == 3.0


@pytest.mark.asyncio
async def test_failures_from_the_log_are_reported_once(world):
    c = PoolClient()
    await c.tick()
    log_watcher.POOL_FAILURES.append(("bot_check", 1700000000))
    await c.tick()
    await c.tick()
    hb = world.heartbeats()
    assert hb[0]["failures"] == [{"kind": "bot_check", "at": 1700000000}]
    assert hb[1]["failures"] == []


@pytest.mark.asyncio
async def test_release_swaps_to_the_next_account_in_one_request(world):
    world.heartbeat = [httpx.Response(200, json={"action": "release"})]
    world.lease = [httpx.Response(200, json=lease_body(TOKEN_A, "L1")),
                   httpx.Response(200, json=lease_body(TOKEN_B, "L2"))]
    c = PoolClient()
    await c.tick()
    await c.tick()
    assert c.lease_id == "L2"
    assert len(world.lease_calls()) == 2
    pushes = world.pushes()
    assert [p["refreshToken"] for p in pushes] == [TOKEN_A, TOKEN_B]  # no "" between


@pytest.mark.asyncio
async def test_release_with_an_empty_pool_signs_the_node_out(world):
    world.heartbeat = [httpx.Response(200, json={"action": "release"})]
    world.lease = [httpx.Response(200, json=lease_body()), httpx.Response(204)]
    c = PoolClient()
    await c.tick()
    await c.tick()
    assert c.lease_id is None
    assert world.pushes()[-1] == {"refreshToken": "", "skipInitialization": True}


@pytest.mark.asyncio
async def test_pool_unreachable_keeps_the_token_and_requeues_failures(world):
    c = PoolClient()
    await c.tick()
    pushes_before = len(world.pushes())
    world.pool_exc = httpx.ConnectError("nope")
    log_watcher.POOL_FAILURES.append(("other", 5))
    await c.tick()
    assert len(world.pushes()) == pushes_before
    assert c.lease_id == "L1"
    assert c.connected is False and c.last_error == "ConnectError"
    assert list(log_watcher.POOL_FAILURES) == [("other", 5)]


@pytest.mark.asyncio
async def test_pool_unreachable_when_leasing_keeps_the_token(world):
    world.heartbeat = [httpx.Response(200, json={"action": "release"})]
    world.lease = [httpx.Response(200, json=lease_body()), httpx.ConnectError("nope")]
    c = PoolClient()
    await c.tick()
    await c.tick()  # heartbeat says release; the follow-up lease request fails
    assert c.connected is False
    assert c.lease_id is None
    assert [p["refreshToken"] for p in world.pushes()] == [TOKEN_A]  # never signed out


@pytest.mark.asyncio
async def test_pool_5xx_is_treated_like_unreachable(world):
    c = PoolClient()
    await c.tick()
    world.heartbeat = [httpx.Response(503)]
    log_watcher.POOL_FAILURES.append(("other", 5))
    await c.tick()
    assert c.connected is False and c.lease_id == "L1"
    assert c.last_error
    assert list(log_watcher.POOL_FAILURES) == [("other", 5)]
    assert all(p["refreshToken"] for p in world.pushes())


@pytest.mark.asyncio
async def test_pool_401_is_recorded(world):
    world.lease = [httpx.Response(401)]
    c = PoolClient()
    await c.tick()
    assert c.connected is False and c.last_error == "Unauthorized"


@pytest.mark.asyncio
async def test_lavalink_restart_gets_the_token_pushed_again(world):
    c = PoolClient()
    await c.tick()
    world.plugin_get = [httpx.Response(200, json={"refreshToken": None})]
    await c.tick()
    assert [p["refreshToken"] for p in world.pushes()] == [TOKEN_A, TOKEN_A]


@pytest.mark.asyncio
async def test_failed_push_is_retried_next_tick(world):
    world.lavalink_down = True
    c = PoolClient()
    await c.tick()
    assert c.lease_id == "L1"
    world.lavalink_down = False
    world.plugin_get = [httpx.Response(200, json={"refreshToken": ""})]
    await c.tick()
    assert [p["refreshToken"] for p in world.pushes()] == [TOKEN_A, TOKEN_A]  # failed, then retried
    assert c._synced is True


@pytest.mark.asyncio
async def test_a_rotated_token_from_the_plugin_is_sent_to_the_pool(world):
    c = PoolClient()
    await c.tick()
    world.plugin_get = [httpx.Response(200, json={"refreshToken": TOKEN_B})]
    await c.tick()
    await c.tick()
    hb = world.heartbeats()
    assert hb[0]["refresh_token"] == TOKEN_B
    assert "refresh_token" not in hb[1]
    assert len(world.pushes()) == 1  # adopted, not re-pushed


@pytest.mark.asyncio
async def test_tick_never_raises(world):
    world.lavalink_down = True
    world.pool_exc = httpx.ConnectError("down")
    c = PoolClient()
    await c.tick()
    c.lease_id = "L9"
    await c.tick()
    world.pool_exc = RuntimeError("boom")
    await c.tick()


@pytest.mark.asyncio
async def test_shutdown_releases_the_lease(world):
    c = PoolClient()
    await c.tick()
    await c.shutdown()
    rel = world.calls("/release")
    assert len(rel) == 1 and rel[0].url.path == "/api/node/lease/L1/release"
    assert json.loads(rel[0].content) == {"reason": "shutdown"}


@pytest.mark.asyncio
async def test_status_has_no_token(world):
    c = PoolClient()
    await c.tick()
    s = c.status()
    assert s == {"connected": True, "has_lease": True, "rotate_at": 1_900_000_000, "last_error": None}


YML = """plugins:
  youtube:
    oauth:
      enabled: false
      refreshToken: "1//operator-token"
"""


@pytest.fixture
def cfg(tmp_path):
    f = tmp_path / "application.yml"
    f.write_text(YML)
    settings = MagicMock()
    settings.config_path = str(f)
    with patch("app.services.yaml_manager.get_settings", return_value=settings), \
         patch.object(pool_client, "get_settings", return_value=settings):
        yield f


@pytest.mark.asyncio
async def test_ensure_pool_config_blanks_an_operator_token_and_is_idempotent(cfg):
    assert await pool_client.ensure_pool_config() is True
    text = cfg.read_text()
    assert "operator-token" not in text
    assert "skipInitialization: true" in text and "enabled: true" in text
    assert await pool_client.ensure_pool_config() is False


@pytest.mark.asyncio
async def test_token_is_never_logged_or_written(world, tmp_path, caplog):
    state = tmp_path / "state.json"
    state.write_text("{}")
    yml = tmp_path / "application.yml"
    yml.write_text(YML)
    settings = MagicMock()
    settings.config_path = str(yml)
    caplog.set_level("DEBUG")
    pool_client.get_settings().config_path = str(yml)
    # Wire the real StateStore to the temp file: any get_state().set(...) the
    # pool path made would land in state.json.
    state_settings = MagicMock()
    state_settings.state_path = str(state)
    with patch("app.services.yaml_manager.get_settings", return_value=settings), \
         patch("app.dependencies.get_settings", return_value=state_settings):
        from app.dependencies import get_state
        get_state().set("probe", "ok")
        assert "probe" in state.read_text()  # the wiring is live
        await pool_client.ensure_pool_config()
        c = PoolClient()
        await c.tick()
        world.pool_exc = httpx.ConnectError("x")
        await c.tick()
        world.pool_exc = None
        world.lavalink_down = True
        await c.tick()
    for secret in (TOKEN_A, "AAAA-secret"):
        assert secret not in caplog.text
        assert secret not in yml.read_text()
        assert secret not in state.read_text()


@pytest.mark.asyncio
async def test_heartbeat_404_drops_the_lease_keeps_the_token_and_releases_nothing(world):
    world.heartbeat = [httpx.Response(404)]
    world.lease = [httpx.Response(200, json=lease_body(TOKEN_A, "L1")),
                   httpx.Response(200, json=lease_body(TOKEN_B, "L2"))]
    c = PoolClient()
    await c.tick()
    log_watcher.POOL_FAILURES.append(("other", 7))
    await c.tick()  # 404
    assert c.lease_id is None and c.connected
    assert list(log_watcher.POOL_FAILURES) == [("other", 7)]
    assert [p["refreshToken"] for p in world.pushes()] == [TOKEN_A]  # no "" push
    await c.tick()  # re-leases
    assert c.lease_id == "L2"
    assert [p["refreshToken"] for p in world.pushes()] == [TOKEN_A, TOKEN_B]
    assert [r.url.path for r in world.requests if r.url.path.startswith("/api/")][:3] == [
        "/api/node/lease", "/api/node/lease/L1/heartbeat", "/api/node/lease"]


@pytest.mark.asyncio
async def test_rotated_token_is_resent_after_a_failed_heartbeat(world):
    c = PoolClient()
    await c.tick()
    world.plugin_get = [httpx.Response(200, json={"refreshToken": TOKEN_B})]
    world.heartbeat = [httpx.Response(503), httpx.Response(200, json={"action": "keep"})]
    await c.tick()  # rotated token adopted, heartbeat fails
    await c.tick()  # resent
    hb = world.heartbeats()
    assert hb[0]["refresh_token"] == TOKEN_B
    assert hb[1]["refresh_token"] == TOKEN_B
    await c.tick()
    assert "refresh_token" not in world.heartbeats()[2]
    assert len(world.pushes()) == 1
