"""Google/YouTube OAuth client: the plugin's device flow, refresh, revoke, identify.

Uses the same client constants as youtube-source 1.18.2 so a token obtained
here is usable by the Lavalink plugin. No database, no logging of bodies:
a response body can echo a token, so errors carry fixed messages only.
"""

import uuid
from dataclasses import dataclass

import httpx

from app.crypto import Token

CLIENT_ID = "861556708454-d6dlm3lh05idd8npek18k6be8ba3oc68.apps.googleusercontent.com"
CLIENT_SECRET = "SboVhoG9s0rNafixCSGGKXAT"
SCOPES = "http://gdata.youtube.com https://www.googleapis.com/auth/youtube"
DEVICE_CODE_URL = "https://www.youtube.com/o/oauth2/device/code"
TOKEN_URL = "https://www.youtube.com/o/oauth2/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
DEVICE_GRANT = "http://oauth.net/grant_type/device/1.0"

_POLL_ERRORS = {
    "authorization_pending": "pending",
    "slow_down": "slow_down",
    "expired_token": "expired",
    "access_denied": "denied",
}


class GoogleUnavailable(Exception):
    """Google did not answer usefully. The message never includes a body."""


@dataclass(frozen=True)
class DeviceFlow:
    device_code: str
    user_code: str
    verification_url: str
    interval: int
    expires_in: int


@dataclass(frozen=True)
class Ok:
    new_token: Token | None
    access_token: Token


@dataclass(frozen=True)
class Refused:
    """Google said the refresh token is no longer valid (invalid_grant)."""


@dataclass(frozen=True)
class Unknown:
    """No verdict: transport error, 5xx, non-JSON, or any other error."""


RefreshResult = Ok | Refused | Unknown


def _json(resp: httpx.Response) -> dict | None:
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _error(resp: httpx.Response) -> str | None:
    data = _json(resp)
    err = data.get("error") if data else None
    return err if isinstance(err, str) else None


class GoogleClient:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def start_device_flow(self) -> DeviceFlow:
        body = {
            "client_id": CLIENT_ID,
            "scope": SCOPES,
            "device_id": uuid.uuid4().hex,
            "device_model": "ytlr::",
        }
        try:
            resp = await self._http.post(DEVICE_CODE_URL, json=body)
        except httpx.HTTPError:
            raise GoogleUnavailable("device code request failed") from None
        data = _json(resp)
        if not resp.is_success or data is None:
            raise GoogleUnavailable(f"device code request returned {resp.status_code}")
        try:
            return DeviceFlow(
                device_code=str(data["device_code"]),
                user_code=str(data["user_code"]),
                verification_url=str(data["verification_url"]),
                interval=int(data["interval"]),
                expires_in=int(data["expires_in"]),
            )
        except (KeyError, TypeError, ValueError):
            raise GoogleUnavailable("device code response malformed") from None

    async def poll(self, device_code: str) -> Token | str:
        body = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": device_code,
            "grant_type": DEVICE_GRANT,
        }
        try:
            resp = await self._http.post(TOKEN_URL, json=body)
        except httpx.HTTPError:
            raise GoogleUnavailable("token poll failed") from None
        # Google reports device-flow state in the body's "error" field, and
        # sends it with HTTP 200 while the user has not yet authorized.
        if resp.status_code >= 500:
            raise GoogleUnavailable(f"token poll returned {resp.status_code}")
        data = _json(resp)
        if data is None:
            raise GoogleUnavailable(f"token poll returned {resp.status_code}")
        err = data.get("error")
        if err is not None:
            answer = _POLL_ERRORS.get(err) if isinstance(err, str) else None
            if answer is None:
                raise GoogleUnavailable("token poll returned an unknown error")
            return answer
        rt = data.get("refresh_token")
        if resp.is_success and isinstance(rt, str) and rt:
            return Token(rt)
        raise GoogleUnavailable("token poll response had no refresh token")

    async def refresh(self, token: Token) -> RefreshResult:
        body = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": token.reveal(),
            "grant_type": "refresh_token",
        }
        try:
            resp = await self._http.post(TOKEN_URL, json=body)
        except httpx.HTTPError:
            return Unknown()
        if resp.is_success:
            data = _json(resp)
            access = data.get("access_token") if data else None
            if not isinstance(access, str) or not access:
                return Unknown()
            rotated = data.get("refresh_token")
            new = Token(rotated) if isinstance(rotated, str) and rotated else None
            return Ok(new_token=new, access_token=Token(access))
        if resp.status_code < 500 and _error(resp) == "invalid_grant":
            return Refused()
        return Unknown()

    async def revoke(self, token: Token) -> bool:
        try:
            resp = await self._http.post(REVOKE_URL, data={"token": token.reveal()})
        except httpx.HTTPError:
            return False
        if resp.status_code == 200:
            return True
        return resp.status_code == 400 and _error(resp) == "invalid_token"

    async def identify(self, access_token: Token) -> str | None:
        try:
            resp = await self._http.get(
                CHANNELS_URL,
                params={"part": "id", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token.reveal()}"},
            )
        except httpx.HTTPError:
            return None
        if not resp.is_success:
            return None
        data = _json(resp)
        items = data.get("items") if data else None
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return None
        cid = items[0].get("id")
        return cid if isinstance(cid, str) and cid else None
