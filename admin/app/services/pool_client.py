"""Pool mode: lease a Google account from the pool service and keep this
node's Lavalink signed in with it.

The leased refresh token lives ONLY on the PoolClient instance. It is never
written to application.yml or state.json and never logged: log lines here
carry exception class names, never request or response bodies.
"""

import asyncio
import logging

import httpx

from app.dependencies import get_config_lock, get_http_client, get_settings
from app.services import log_watcher
from app.services import yaml_manager

logger = logging.getLogger(__name__)

OAUTH_PATH = ["plugins", "youtube", "oauth"]
REQUEST_TIMEOUT = 10.0


class PoolError(Exception):
    """The pool was unreachable, answered 5xx, or refused us."""


async def ensure_pool_config() -> bool:
    """Make the plugin's oauth block inert: enabled, no token, no device flow.

    Returns whether the file was written. Idempotent.
    """
    settings = get_settings()
    async with get_config_lock():
        data = await yaml_manager.read_config()
        oauth = yaml_manager.get_nested(data, OAUTH_PATH)
        if (
            isinstance(oauth, dict)
            and oauth.get("enabled") is True
            and oauth.get("refreshToken") == ""
            and oauth.get("skipInitialization") is True
        ):
            return False
        yaml_manager.set_nested(data, OAUTH_PATH + ["enabled"], True)
        yaml_manager.set_nested(data, OAUTH_PATH + ["refreshToken"], "")
        yaml_manager.set_nested(data, OAUTH_PATH + ["skipInitialization"], True)
        yaml_manager.write_config_to_disk(data, settings.config_path)
        return True


class PoolClient:
    def __init__(self) -> None:
        self.lease_id: str | None = None
        self.rotate_at: int | None = None
        self.connected: bool = False
        self.last_error: str | None = None
        self.heartbeat_seconds: int = 60
        self._token: str | None = None
        self._synced: bool = False  # Lavalink holds self._token
        self._node_has_token: bool = False
        self._unsent_refresh: str | None = None

    def status(self) -> dict:
        return {
            "connected": self.connected,
            "has_lease": self.lease_id is not None,
            "rotate_at": self.rotate_at,
            "last_error": self.last_error,
        }

    # ---- pool HTTP -------------------------------------------------------

    def _pool_headers(self) -> dict:
        return {"Authorization": f"Bearer {get_settings().pool_node_token}"}

    async def _pool_post(self, path: str, body: dict | None = None) -> httpx.Response:
        settings = get_settings()
        url = f"{settings.pool_url.rstrip('/')}{path}"
        try:
            res = await get_http_client().post(
                url, headers=self._pool_headers(), json=body or {}, timeout=REQUEST_TIMEOUT
            )
        except httpx.HTTPError as e:
            raise PoolError(type(e).__name__) from None
        if res.status_code >= 500:
            raise PoolError(f"HTTP {res.status_code}")
        if res.status_code == 401:
            raise PoolError("Unauthorized")
        return res

    def _pool_ok(self) -> None:
        self.connected = True
        self.last_error = None

    def _pool_failed(self, e: Exception) -> None:
        self.connected = False
        self.last_error = str(e) if isinstance(e, PoolError) else type(e).__name__
        logger.warning("Pool unavailable (%s); keeping the current token", self.last_error)

    # ---- Lavalink --------------------------------------------------------

    async def _push(self, token: str) -> bool:
        settings = get_settings()
        try:
            res = await get_http_client().post(
                f"{settings.lavalink_url}/youtube",
                headers={"Authorization": settings.lavalink_password},
                json={"refreshToken": token, "skipInitialization": True},
                timeout=REQUEST_TIMEOUT,
            )
            res.raise_for_status()
        except Exception as e:
            logger.warning("Pushing the account to Lavalink failed (%s); retrying next tick", type(e).__name__)
            return False
        self._node_has_token = bool(token)
        return True

    async def _plugin_refresh_token(self) -> str | None | bool:
        """The plugin's current refresh token ('' or None when empty);
        False when Lavalink could not be asked."""
        settings = get_settings()
        try:
            res = await get_http_client().get(
                f"{settings.lavalink_url}/youtube",
                headers={"Authorization": settings.lavalink_password},
                timeout=REQUEST_TIMEOUT,
            )
            res.raise_for_status()
            return res.json().get("refreshToken") or None
        except Exception:
            return False

    async def _playing_minutes(self) -> float:
        from app.services import lavalink

        try:
            stats = await lavalink.get_stats()
            return float(stats.get("playingPlayers", 0)) * self.heartbeat_seconds / 60
        except Exception:
            return 0.0

    # ---- the cycle -------------------------------------------------------

    async def tick(self) -> None:
        try:
            if self.lease_id is None:
                await self._lease()
            else:
                await self._heartbeat()
        except Exception as e:  # tick must never raise
            self.last_error = type(e).__name__
            logger.warning("Pool tick failed (%s)", self.last_error)

    async def _lease(self) -> None:
        try:
            res = await self._pool_post("/api/node/lease")
            if res.status_code == 200:
                body = res.json()
            elif res.status_code == 204:
                body = None
            else:
                raise PoolError(f"HTTP {res.status_code}")
        except Exception as e:
            self._pool_failed(e)
            return
        self._pool_ok()
        if body is None:
            # Empty pool: sign the node out, and retry next tick.
            self.lease_id = None
            self.rotate_at = None
            self._token = None
            self._unsent_refresh = None
            if self._node_has_token:
                await self._push("")
            return
        self.lease_id = body["lease_id"]
        self.rotate_at = body.get("rotate_at")
        self.heartbeat_seconds = int(body.get("heartbeat_seconds") or self.heartbeat_seconds)
        self._token = body["refresh_token"]
        self._unsent_refresh = None
        self._synced = await self._push(self._token)

    async def _heartbeat(self) -> None:
        plugin_token = await self._plugin_refresh_token()
        if plugin_token is None:
            self._synced = False  # Lavalink restarted: it holds nothing
        elif plugin_token and plugin_token != self._token:
            self._token = plugin_token  # the plugin was issued a new one
            self._unsent_refresh = plugin_token
            self._synced = True
        if not self._synced and self._token:
            self._synced = await self._push(self._token)

        minutes = await self._playing_minutes()
        failures = [
            {"kind": kind, "at": at}
            for kind, at in _drain(log_watcher.POOL_FAILURES)
        ]
        body: dict = {"playing_minutes": minutes, "failures": failures}
        if self._unsent_refresh:
            body["refresh_token"] = self._unsent_refresh

        try:
            res = await self._pool_post(f"/api/node/lease/{self.lease_id}/heartbeat", body)
            if res.status_code == 404:
                # The pool no longer knows this lease; ask for a new one.
                # Keep the token (the node keeps playing) and requeue what
                # we drained; _unsent_refresh is left for the next lease.
                for item in failures:
                    log_watcher.POOL_FAILURES.append((item["kind"], item["at"]))
                self.lease_id = None
                self.rotate_at = None
                self._pool_ok()
                return
            if res.status_code != 200:
                raise PoolError(f"HTTP {res.status_code}")
            action = res.json().get("action")
        except Exception as e:
            for item in failures:
                log_watcher.POOL_FAILURES.append((item["kind"], item["at"]))
            self._pool_failed(e)
            return
        self._pool_ok()
        self._unsent_refresh = None
        if action == "release":
            self.lease_id = None
            self.rotate_at = None
            await self._lease()  # swap accounts in one call

    async def shutdown(self) -> None:
        if self.lease_id is None:
            return
        try:
            await self._pool_post(
                f"/api/node/lease/{self.lease_id}/release", {"reason": "shutdown"}
            )
            self.lease_id = None
        except Exception as e:
            logger.warning("Releasing the lease on shutdown failed (%s)", type(e).__name__)

    async def run(self) -> None:
        try:
            await ensure_pool_config()
        except Exception as e:
            logger.warning("ensure_pool_config failed (%s)", type(e).__name__)
        try:
            while True:
                await self.tick()
                await asyncio.sleep(self.heartbeat_seconds)
        except asyncio.CancelledError:
            await self.shutdown()
            raise


def _drain(dq) -> list:
    items = []
    while dq:
        items.append(dq.popleft())
    return items


_client: PoolClient | None = None


def get_pool_client() -> PoolClient:
    global _client
    if _client is None:
        _client = PoolClient()
    return _client
