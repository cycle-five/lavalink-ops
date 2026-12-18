"""Account commands for ``python -m app.cli account ...``.

The async logic takes its Google client, clock and sleep as arguments so
tests can run it with fakes. Output is fixed text plus ids and the device
flow's user code and URL: never a token, device code or proxy password.
"""

import sys
from collections.abc import Awaitable, Callable

from . import accounts
from .crypto import TokenBox
from .google import GoogleClient, GoogleUnavailable, Ok, Refused

OWNER = "operator"

Sleep = Callable[[float], Awaitable[None]]
Now = Callable[[], int]


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


async def attach(
    conn, google: GoogleClient, box: TokenBox, label: str, max_accounts: int,
    now: Now, sleep: Sleep,
) -> int:
    try:
        flow = await google.start_device_flow()
    except GoogleUnavailable as e:
        _err(f"Google unavailable: {e}")
        return 1
    t0 = now()
    try:
        account_id = accounts.begin_attach(
            conn, OWNER, label, flow.device_code, flow.user_code,
            flow.verification_url, flow.interval, t0 + flow.expires_in,
            t0, max_accounts,
        )
    except accounts.AttachLimit as e:
        _err(f"attach limit reached ({e.reason}); remove an account or finish"
             " the pending attach first")
        return 1
    print(f"Open {flow.verification_url} and enter code {flow.user_code}")
    print(f"Waiting up to {flow.expires_in}s ...", flush=True)
    interval = max(flow.interval, 1)
    deadline = t0 + flow.expires_in
    token = None
    try:
        while now() < deadline:
            await sleep(interval)
            result = await google.poll(flow.device_code)
            if result == "slow_down":
                interval += 5
            elif result in ("expired", "denied"):
                _err(f"device flow ended: {result}")
                accounts.abandon_attach(conn, account_id)
                return 1
            elif result != "pending":
                token = result
                break
        else:
            _err("device flow timed out")
            accounts.abandon_attach(conn, account_id)
            return 1
    except GoogleUnavailable as e:
        _err(f"Google unavailable: {e}")
        accounts.abandon_attach(conn, account_id)
        return 1
    except BaseException:
        accounts.abandon_attach(conn, account_id)
        raise

    channel_id = None
    refreshed = await google.refresh(token)
    print(f"post-attach refresh: {'ok' if isinstance(refreshed, Ok) else 'unknown'}")
    if isinstance(refreshed, Ok):
        channel_id = await google.identify(refreshed.access_token)
        if refreshed.new_token is not None:
            token = refreshed.new_token
    try:
        accounts.finish_attach(conn, account_id, box.seal(token), channel_id, now())
    except accounts.DuplicateAccount:
        _err("this Google account is already attached; nothing was added")
        return 1
    print(f"attached account {account_id}")
    print(f"identify returned a channel id: {channel_id is not None}")
    return 0


def list_accounts(conn) -> int:
    rows = conn.execute(
        "SELECT id, owner, label, state FROM accounts ORDER BY id"
    ).fetchall()
    for r in rows:
        print(f"{r['id']}\t{r['owner'] or '-'}\t{r['label'] or '-'}\t{r['state']}")
    return 0


async def remove(conn, google: GoogleClient, box: TokenBox, account_id: int, now: Now) -> int:
    row = conn.execute(
        "SELECT owner, token FROM accounts WHERE id=?", (account_id,)
    ).fetchone()
    if row is None or row["owner"] is None or row["token"] is None:
        _err(f"no attached account {account_id}")
        return 1
    owner = row["owner"]
    token = box.open(row["token"])
    first = await google.refresh(token)
    if not isinstance(first, Ok):
        _err("refresh before revoke did not succeed; aborting")
        return 1
    print("refresh before revoke: ok")
    if first.new_token is not None:
        token = first.new_token
    accepted = await google.revoke(token)
    print(f"revoke accepted: {accepted}")
    second = await google.refresh(token)
    if isinstance(second, Refused) and not accepted:
        _err("INCONCLUSIVE: revoke call not accepted, yet refresh is refused")
        return 2
    if isinstance(second, Refused):
        print("REVOKED: refresh now refused")
        accounts.mark_removed(conn, account_id, owner, now())
        accounts.scrub(conn, account_id)
        return 0
    if isinstance(second, Ok):
        print("NOT REVOKED: refresh still works")
        return 1
    _err("INCONCLUSIVE: Google gave no verdict on the second refresh")
    return 2
