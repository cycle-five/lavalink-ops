"""Process singletons, with ``set_*`` for tests.

Database access is one connection per request (``get_conn`` yields and
closes), never a process-wide shared connection: FastAPI runs sync routes on
a threadpool and sqlite connections are not shareable across threads.
"""

from collections.abc import Callable, Iterator

import httpx

from . import db
from .config import get_settings
from .crypto import TokenBox
from .google import GoogleClient

_conn_factory: Callable[[], "db.sqlite3.Connection"] | None = None
_box: TokenBox | None = None
_http: httpx.AsyncClient | None = None
_google: GoogleClient | None = None


def set_conn_factory(f) -> None:
    global _conn_factory
    _conn_factory = f


def set_box(box: TokenBox) -> None:
    global _box
    _box = box


def set_http(client: httpx.AsyncClient) -> None:
    global _http
    _http = client


def set_google(g: GoogleClient) -> None:
    global _google
    _google = g


def reset() -> None:
    global _conn_factory, _box, _http, _google
    _conn_factory = _box = _http = _google = None


def get_conn() -> Iterator:
    if _conn_factory is not None:
        conn = _conn_factory()
    else:
        path = get_settings().pool_db_path
        conn = db.connect(path, check_same_thread=False, create_schema=False)
    try:
        yield conn
    finally:
        conn.close()


def get_box() -> TokenBox:
    global _box
    if _box is None:
        _box = TokenBox(get_settings().pool_token_key)
    return _box


def get_http() -> httpx.AsyncClient:
    if _http is None:
        raise RuntimeError("http client not initialised")
    return _http


def get_google() -> GoogleClient:
    global _google
    if _google is None:
        _google = GoogleClient(get_http())
    return _google
