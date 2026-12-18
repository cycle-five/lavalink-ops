import httpx
import pytest

from app import account_cli, accounts, cli, db, deps
from app.config import Settings
from app.crypto import Token
from app.google import DeviceFlow, GoogleUnavailable, Ok, Refused, Unknown

from .conftest import add_idle

FLOW = DeviceFlow("DEVICE-SECRET", "ABC-DEF", "https://www.google.com/device", 5, 100)
SECRETS = ("DEVICE-SECRET", "rt-secret", "at-secret", "rt-rotated")


class Clock:
    def __init__(self):
        self.t = 1000

    def now(self):
        return self.t

    async def sleep(self, s):
        self.t += s


class FakeGoogle:
    def __init__(self, polls=(), refreshes=(), revoke=True, flow=FLOW, channel="UC1"):
        self.polls = list(polls)
        self.refreshes = list(refreshes)
        self.revoke_result = revoke
        self.flow = flow
        self.channel = channel

    async def start_device_flow(self):
        if isinstance(self.flow, Exception):
            raise self.flow
        return self.flow

    async def poll(self, code):
        r = self.polls.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def refresh(self, token):
        return self.refreshes.pop(0)

    async def revoke(self, token):
        return self.revoke_result

    async def identify(self, access):
        return self.channel


def ok(new=None):
    return Ok(new_token=new, access_token=Token("at-secret"))


async def run_attach(conn, box, g, clk=None, max_accounts=3):
    clk = clk or Clock()
    return await account_cli.attach(conn, g, box, "lbl", max_accounts, clk.now, clk.sleep)


def assert_clean(capsys):
    cap = capsys.readouterr()
    for s in SECRETS:
        assert s not in cap.out + cap.err
    return cap


@pytest.mark.asyncio
async def test_attach_success_honours_slow_down(conn, box, capsys):
    clk = Clock()
    g = FakeGoogle(polls=["pending", "slow_down", Token("rt-secret")],
                   refreshes=[ok(Token("rt-rotated"))])
    assert await run_attach(conn, box, g, clk) == 0
    assert clk.t == 1000 + 5 + 5 + 10  # slow_down adds 5 to the interval
    cap = assert_clean(capsys)
    assert "Open https://www.google.com/device and enter code ABC-DEF" in cap.out
    row = conn.execute("SELECT * FROM accounts").fetchone()
    assert (row["owner"], row["label"], row["state"], row["google_id"]) == (
        "operator", "lbl", "idle", "UC1")
    assert box.open(row["token"]).reveal() == "rt-rotated"
    assert conn.execute("SELECT COUNT(*) FROM device_flows").fetchone()[0] == 0


@pytest.mark.parametrize("outcome", ["denied", "expired"])
@pytest.mark.asyncio
async def test_attach_denied_or_expired_abandons(conn, box, capsys, outcome):
    assert await run_attach(conn, box, FakeGoogle(polls=[outcome])) == 1
    assert outcome in assert_clean(capsys).err
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_attach_timeout_abandons(conn, box, capsys):
    g = FakeGoogle(polls=["pending"] * 50)
    assert await run_attach(conn, box, g) == 1
    assert "timed out" in assert_clean(capsys).err
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_attach_google_unavailable_abandons(conn, box, capsys):
    g = FakeGoogle(polls=[GoogleUnavailable("token poll failed")])
    assert await run_attach(conn, box, g) == 1
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_attach_limit(conn, box, capsys):
    add_idle(conn, box, owner="operator", label="x")
    assert await run_attach(conn, box, FakeGoogle(), max_accounts=1) == 1
    assert "limit" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_attach_duplicate_account(conn, box, capsys):
    cur = add_idle(conn, box, owner="u1", label="x")
    conn.execute("UPDATE accounts SET google_id='UC1' WHERE id=?", (cur,))
    g = FakeGoogle(polls=[Token("rt-secret")], refreshes=[ok()])
    assert await run_attach(conn, box, g) == 1
    assert "already attached" in assert_clean(capsys).err
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_account_list_has_no_token(conn, box, capsys):
    add_idle(conn, box, owner="u1", label="mine")
    add_idle(conn, box, owner="operator", label="other")
    assert account_cli.list_accounts(conn) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["1\tu1\tmine\tidle", "2\toperator\tother\tidle"]
    assert "rt-" not in "".join(out)


async def run_remove(conn, box, g, account_id=1):
    return await account_cli.remove(conn, g, box, account_id, Clock().now)


@pytest.mark.asyncio
async def test_remove_success_any_owner(conn, box, capsys):
    add_idle(conn, box, owner="donor9", label="a")
    g = FakeGoogle(refreshes=[ok(), Refused()])
    assert await run_remove(conn, box, g) == 0
    assert "REVOKED" in assert_clean(capsys).out
    row = conn.execute("SELECT * FROM accounts WHERE id=1").fetchone()
    assert row["state"] == "removed" and row["token"] is None and row["owner"] is None


@pytest.mark.asyncio
async def test_remove_not_revoked(conn, box, capsys):
    add_idle(conn, box)
    g = FakeGoogle(refreshes=[ok(), ok()])
    assert await run_remove(conn, box, g) == 1
    assert "NOT REVOKED" in capsys.readouterr().out
    assert conn.execute("SELECT state FROM accounts").fetchone()[0] == "idle"


@pytest.mark.asyncio
async def test_remove_inconclusive_paths(conn, box, capsys):
    add_idle(conn, box)
    assert await run_remove(conn, box, FakeGoogle(refreshes=[ok(), Unknown()])) == 2
    assert await run_remove(
        conn, box, FakeGoogle(refreshes=[ok(), Refused()], revoke=False)) == 2
    assert conn.execute("SELECT state FROM accounts").fetchone()[0] == "idle"


@pytest.mark.asyncio
async def test_remove_aborts_when_first_refresh_fails_or_missing(conn, box, capsys):
    add_idle(conn, box)
    assert await run_remove(conn, box, FakeGoogle(refreshes=[Refused()])) == 1
    assert await run_remove(conn, box, FakeGoogle(), account_id=99) == 1


# --- proxy helper ---------------------------------------------------------

def settings(**kw):
    return Settings(**kw)


@pytest.mark.asyncio
async def test_proxy_not_configured_is_direct():
    http = deps.make_google_http(settings())
    assert not http._mounts
    await http.aclose()


@pytest.mark.asyncio
async def test_proxy_configured_routes_via_proxy():
    http = deps.make_google_http(settings(
        pool_proxy_host="proxy.example", pool_proxy_port=3128,
        pool_proxy_user="us er", pool_proxy_password="p@ss:/w?#%d"))
    (transport,) = [t for t in http._mounts.values() if t is not None]
    pool = transport._pool
    assert str(pool._proxy_url.host, "ascii") == "proxy.example"
    assert pool._proxy_url.port == 3128
    # credentials are percent-encoded into the header value, round-trip intact
    import base64
    hdr = dict(pool._proxy_headers)[b"Proxy-Authorization"]
    assert base64.b64decode(hdr.split()[1]) == b"us er:p@ss:/w?#%d"
    await http.aclose()


def test_require_proxy_without_host_refuses():
    with pytest.raises(deps.ProxyRequired) as e:
        deps.make_google_http(settings(pool_require_proxy=True,
                                       pool_proxy_password="hunter2"))
    assert "hunter2" not in str(e.value)


@pytest.mark.asyncio
async def test_require_proxy_with_host_ok():
    http = deps.make_google_http(settings(pool_require_proxy=True,
                                          pool_proxy_host="p", pool_proxy_port=1))
    await http.aclose()


def test_cli_refuses_without_proxy_and_never_prints_password(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("POOL_REQUIRE_PROXY", "true")
    monkeypatch.setenv("POOL_PROXY_PASSWORD", "hunter2-secret")
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        path = str(tmp_path / "p.db")
        assert cli.main(["account", "attach", "x"], db_path=path) == 1
        cap = capsys.readouterr()
        assert "POOL_REQUIRE_PROXY" in cap.err
        assert "hunter2-secret" not in cap.out + cap.err
        assert db.connect(path).execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    finally:
        get_settings.cache_clear()


def test_cli_account_list_wiring(tmp_path, capsys):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    accounts.begin_attach(conn, "operator", "l", "dc", "uc", "u", 5, 10**10, 0, 3)
    conn.close()
    assert cli.main(["account", "list"], db_path=path) == 0
    out = capsys.readouterr().out
    assert out == "1\toperator\tl\tattaching\n"
