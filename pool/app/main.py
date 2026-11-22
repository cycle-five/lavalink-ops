"""One process, two listeners: donor pages and the private lease API."""

import asyncio
import contextlib
import signal

import httpx
import uvicorn

from . import db, deps
from .config import get_settings
from .donor_app import app as donor_app
from .node_app import app as node_app


def _server(app, host: str, port: int) -> uvicorn.Server:
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="info")
    )
    # Signals are handled once, by run(), for both servers.
    server.capture_signals = contextlib.nullcontext
    return server


async def run() -> None:
    s = get_settings()
    if not s.pool_secret_key.strip():
        raise SystemExit("POOL_SECRET_KEY is empty; refusing to start")
    db.connect(s.pool_db_path).close()  # create the schema before serving
    async with httpx.AsyncClient(timeout=15) as http:
        deps.set_http(http)
        servers = [
            _server(donor_app, s.pool_bind_host, s.pool_port),
            _server(node_app, s.pool_node_bind_host, s.pool_node_port),
        ]

        def stop() -> None:
            for srv in servers:
                srv.should_exit = True

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        async def serve(srv: uvicorn.Server) -> None:
            try:
                await srv.serve()
            finally:
                stop()  # either listener ending (even failing) stops the other

        await asyncio.gather(*(serve(srv) for srv in servers))


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
