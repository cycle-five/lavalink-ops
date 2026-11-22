import json
import re

import httpx
import pytest

from app.crypto import Token
from app.google import (
    CLIENT_ID,
    CLIENT_SECRET,
    SCOPES,
    GoogleClient,
    GoogleUnavailable,
    Ok,
    Refused,
    Unknown,
)

pytestmark = pytest.mark.asyncio


def client_for(handler) -> GoogleClient:
    return GoogleClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def reply(status=200, body=None):
    def handler(request):
        return httpx.Response(status, json=body)

    return handler


async def test_device_flow_sends_the_plugins_constants():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "device_code": "dc", "user_code": "ABC-DEF",
            "verification_url": "https://www.google.com/device",
            "interval": 5, "expires_in": 1800,
        })

    flow = await client_for(handler).start_device_flow()
    (req,) = seen
    assert req.method == "POST"
    assert str(req.url) == "https://www.youtube.com/o/oauth2/device/code"
    body = json.loads(req.content)
    assert body["client_id"] == CLIENT_ID
    assert body["scope"] == SCOPES
    assert body["device_model"] == "ytlr::"
    assert re.fullmatch(r"[0-9a-f]{32}", body["device_id"])
    assert (flow.device_code, flow.user_code, flow.interval, flow.expires_in) == (
        "dc", "ABC-DEF", 5, 1800)
    assert flow.verification_url == "https://www.google.com/device"


async def test_device_flow_failures_are_unavailable():
    for handler in (reply(500, {}), reply(200, {"nope": 1}),
                    lambda r: httpx.Response(200, text="<html>")):
        with pytest.raises(GoogleUnavailable):
            await client_for(handler).start_device_flow()

    def boom(request):
        raise httpx.ConnectTimeout("t")

    with pytest.raises(GoogleUnavailable):
        await client_for(boom).start_device_flow()


async def test_poll_maps_each_answer():
    for err, want in [("authorization_pending", "pending"), ("slow_down", "slow_down"),
                      ("expired_token", "expired"), ("access_denied", "denied")]:
        got = await client_for(reply(200, {"error": err})).poll("dc")
        assert got == want
        # a 4xx carrying the same body maps the same way
        assert await client_for(reply(400, {"error": err})).poll("dc") == want
    tok = await client_for(reply(200, {
        "refresh_token": "r", "access_token": "a", "expires_in": 3600})).poll("dc")
    assert isinstance(tok, Token) and tok.reveal() == "r"


async def test_poll_pending_is_200_with_error_body():
    # Real wire shape: Google answers 200 with an error body while waiting.
    body = {"error": "authorization_pending", "error_description": "Precondition Required"}
    assert await client_for(reply(200, body)).poll("dc") == "pending"


async def test_poll_other_answers_are_unavailable():
    for handler in (reply(400, {"error": "weird"}), reply(200, {"error": "weird"}),
                    reply(500, {}),
                    reply(200, {"access_token": "a"}),
                    lambda r: httpx.Response(200, text="<html>")):
        with pytest.raises(GoogleUnavailable):
            await client_for(handler).poll("dc")


async def test_poll_sends_the_device_grant_type():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(400, json={"error": "authorization_pending"})

    await client_for(handler).poll("dc")
    assert seen == [{
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "code": "dc",
        "grant_type": "http://oauth.net/grant_type/device/1.0",
    }]


async def test_refresh_ok_carries_a_rotated_token_when_google_sends_one():
    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={
            "access_token": "acc", "refresh_token": "new", "expires_in": 3600})

    res = await client_for(handler).refresh(Token("old"))
    assert isinstance(res, Ok)
    assert res.new_token.reveal() == "new"
    assert res.access_token.reveal() == "acc"
    url, body = seen[0]
    assert url == "https://www.youtube.com/o/oauth2/token"
    assert body == {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                    "refresh_token": "old", "grant_type": "refresh_token"}


async def test_refresh_ok_without_rotation_has_no_new_token():
    res = await client_for(reply(200, {"access_token": "acc", "expires_in": 3600})
                           ).refresh(Token("old"))
    assert isinstance(res, Ok) and res.new_token is None
    assert res.access_token.reveal() == "acc"


async def test_refresh_invalid_grant_is_refused():
    res = await client_for(reply(400, {"error": "invalid_grant"})).refresh(Token("old"))
    assert isinstance(res, Refused)


async def test_refresh_5xx_timeout_and_html_are_unknown():
    def boom(request):
        raise httpx.ReadTimeout("t")

    for handler in (reply(503, {"error": "backend"}), boom,
                    lambda r: httpx.Response(200, text="<html>"),
                    reply(400, {"error": "other"}),
                    reply(200, {"no": "access token"})):
        res = await client_for(handler).refresh(Token("old"))
        assert isinstance(res, Unknown)
        assert not isinstance(res, Refused)


async def test_revoke_true_on_200_and_on_already_revoked_false_on_500_and_on_timeout():
    seen = []

    def ok(request):
        seen.append(request)
        return httpx.Response(200)

    assert await client_for(ok).revoke(Token("r1")) is True
    assert str(seen[0].url) == "https://oauth2.googleapis.com/revoke"
    assert seen[0].content == b"token=r1"
    assert await client_for(reply(400, {"error": "invalid_token"})).revoke(Token("r")) is True
    assert await client_for(reply(400, {"error": "other"})).revoke(Token("r")) is False
    assert await client_for(reply(500, {})).revoke(Token("r")) is False
    assert await client_for(lambda r: httpx.Response(400, text="<html>")).revoke(Token("r")) is False

    def boom(request):
        raise httpx.ConnectTimeout("t")

    assert await client_for(boom).revoke(Token("r")) is False


async def test_identify_returns_the_channel_id_or_none():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"items": [{"id": "UC123"}]})

    assert await client_for(handler).identify(Token("acc")) == "UC123"
    req = seen[0]
    assert req.headers["authorization"] == "Bearer acc"
    assert req.url.host == "www.googleapis.com"
    assert req.url.path == "/youtube/v3/channels"
    assert dict(req.url.params) == {"part": "id", "mine": "true"}

    def boom(request):
        raise httpx.ReadTimeout("t")

    for h in (reply(200, {"items": []}), reply(200, {}), reply(401, {}), boom,
              lambda r: httpx.Response(200, text="<html>"),
              reply(200, {"items": [{"x": 1}]})):
        assert await client_for(h).identify(Token("acc")) is None


async def test_poll_5xx_with_a_known_error_name_is_unavailable_not_pending():
    for err in ("authorization_pending", "slow_down", "expired_token", "access_denied"):
        with pytest.raises(GoogleUnavailable):
            await client_for(reply(503, {"error": err})).poll("dc")


async def test_poll_transport_error_is_unavailable():
    def boom(request):
        raise httpx.ConnectError("down")

    with pytest.raises(GoogleUnavailable):
        await client_for(boom).poll("dc")


async def test_refresh_5xx_invalid_grant_is_unknown_not_refused():
    res = await client_for(reply(503, {"error": "invalid_grant"})).refresh(Token("old"))
    assert isinstance(res, Unknown)


async def test_errors_never_carry_the_response_body():
    leak = "1//leak"
    cases = (
        (500, {"refresh_token": leak}),
        (200, {"junk": leak}),
        (503, {"error": "authorization_pending", "refresh_token": leak}),
    )
    for call in (lambda c: c.start_device_flow(), lambda c: c.poll("dc")):
        for status, body in cases:
            with pytest.raises(GoogleUnavailable) as ei:
                await call(client_for(reply(status, body)))
            assert leak not in str(ei.value) and leak not in repr(ei.value)
