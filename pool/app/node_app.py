"""The private lease API nodes talk to. Every route but healthz needs a bearer.

A refresh token appears in exactly one response: ``POST /lease`` 200. Error
bodies are built here without echoing the request (FastAPI's default 422 body
includes the offending input, which could be a token).
"""

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import clock, leases, nodes
from .config import Settings, get_settings
from .crypto import Token, TokenBox
from .deps import get_box, get_conn

app = FastAPI(title="lavalink-pool node API", docs_url=None, redoc_url=None, openapi_url=None)

KNOWN_KINDS = {"refresh_refused", "login_required", "bot_check", "other"}


def _kind(raw: str | None) -> str:
    return raw if raw in KNOWN_KINDS else "other"


@app.exception_handler(RequestValidationError)
async def _validation(_request, exc: RequestValidationError):
    # loc + msg only: never the input, which may hold a refresh token.
    detail = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


def node_id(
    authorization: str | None = Header(default=None), conn=Depends(get_conn)
) -> int:
    scheme, _, bearer = (authorization or "").partition(" ")
    nid = nodes.authenticate(conn, bearer) if scheme.lower() == "bearer" else None
    if nid is None:
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
    return nid


class FailureIn(BaseModel):
    kind: str = Field(max_length=64)
    at: int


class HeartbeatIn(BaseModel):
    playing_minutes: float
    failures: list[FailureIn] = Field(default_factory=list, max_length=100)
    refresh_token: str | None = Field(default=None, max_length=4096)


class ReleaseIn(BaseModel):
    reason: str
    kind: str | None = Field(default=None, max_length=64)

    def model_post_init(self, _ctx) -> None:
        if self.reason not in ("rotated", "failed", "shutdown"):
            raise ValueError("reason must be rotated, failed or shutdown")


@app.get("/api/node/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/api/node/lease")
def acquire(
    nid: int = Depends(node_id),
    conn=Depends(get_conn),
    box: TokenBox = Depends(get_box),
    s: Settings = Depends(get_settings),
):
    lease = leases.acquire(conn, nid, clock.now(), s)
    if lease is None:
        return Response(status_code=204)
    return JSONResponse(
        {
            "lease_id": lease.id,
            "refresh_token": box.open(lease.sealed_token).reveal(),
            "heartbeat_seconds": s.pool_heartbeat_seconds,
            "rotate_at": lease.rotate_at,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/node/lease/{lease_id}/heartbeat")
def heartbeat(
    lease_id: str,
    body: HeartbeatIn,
    nid: int = Depends(node_id),
    conn=Depends(get_conn),
    box: TokenBox = Depends(get_box),
    s: Settings = Depends(get_settings),
):
    limit = s.pool_heartbeat_seconds / 60 * 10000
    if not (0 <= body.playing_minutes <= limit):
        raise HTTPException(422, "playing_minutes out of range")
    sealed = box.seal(Token(body.refresh_token)) if body.refresh_token else None
    action = leases.heartbeat(
        conn,
        lease_id,
        nid,
        body.playing_minutes,
        [(_kind(f.kind), f.at) for f in body.failures],
        sealed,
        clock.now(),
        s,
    )
    return {"action": action}


@app.post("/api/node/lease/{lease_id}/release", status_code=204)
def release(
    lease_id: str,
    body: ReleaseIn,
    nid: int = Depends(node_id),
    conn=Depends(get_conn),
    s: Settings = Depends(get_settings),
):
    leases.release(conn, lease_id, nid, body.reason, _kind(body.kind), clock.now(), s)
    return Response(status_code=204)
