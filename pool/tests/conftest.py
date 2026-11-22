"""Shared test fixtures.

Env defaults are set before any ``app`` import because ``Settings`` has
required fields; real env still wins (``setdefault``).
"""

import os

os.environ.setdefault("POOL_PUBLIC_URL", "http://testserver")
os.environ.setdefault("POOL_SECRET_KEY", "test-secret-key")
os.environ.setdefault("POOL_TOKEN_KEY", "r4gXIrBMrHpbLztxWD5vE9k0tUd_1Ws4eYY-sg5WHf4=")
os.environ.setdefault("DISCORD_CLIENT_ID", "test-client-id")
os.environ.setdefault("DISCORD_CLIENT_SECRET", "test-client-secret")

import pytest

from app import db
from app.config import get_settings
from app.crypto import TokenBox


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def box():
    return TokenBox(get_settings().pool_token_key)
