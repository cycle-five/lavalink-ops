"""First proof of the account pool against real Google. Run inside the container:

    python scripts/first_proof.py attach
    python scripts/first_proof.py revoke <account-id>

Never prints a token: tokens live in ``Token`` wrappers (repr is ``<token>``)
and the only output is fixed text plus ids.
"""

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

# `python scripts/first_proof.py` puts scripts/ on sys.path, not the app root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import accounts, clock, db  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.crypto import TokenBox  # noqa: E402
from app.google import GoogleClient, GoogleUnavailable, Ok, Refused  # noqa: E402

OWNER = "proof"
LABEL = "first-proof"


async def attach() -> int:
    s = get_settings()
    conn = db.connect(s.pool_db_path)
    box = TokenBox(s.pool_token_key)
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            google = GoogleClient(http)
            flow = await google.start_device_flow()
            now = clock.now()
            account_id = accounts.begin_attach(
                conn, OWNER, LABEL, flow.device_code, flow.user_code,
                flow.verification_url, flow.interval, now + flow.expires_in,
                now, s.pool_max_accounts_per_donor,
            )
            print(f"Open {flow.verification_url} and enter code {flow.user_code}")
            print(f"Waiting up to {flow.expires_in}s ...", flush=True)
            interval = max(flow.interval, 1)
            deadline = now + flow.expires_in
            try:
                while clock.now() < deadline:
                    await asyncio.sleep(interval)
                    result = await google.poll(flow.device_code)
                    if result == "slow_down":
                        interval += 5
                    elif result in ("expired", "denied"):
                        print(f"device flow ended: {result}", file=sys.stderr)
                        accounts.abandon_attach(conn, account_id)
                        return 1
                    elif result != "pending":
                        token = result
                        break
                else:
                    print("device flow timed out", file=sys.stderr)
                    accounts.abandon_attach(conn, account_id)
                    return 1
            except GoogleUnavailable as e:
                print(f"Google unavailable: {e}", file=sys.stderr)
                accounts.abandon_attach(conn, account_id)
                return 1

            channel_id = None
            refreshed = await google.refresh(token)
            print(f"post-attach refresh: {'ok' if isinstance(refreshed, Ok) else 'unknown'}")
            if isinstance(refreshed, Ok):
                channel_id = await google.identify(refreshed.access_token)
                if refreshed.new_token is not None:
                    token = refreshed.new_token
            accounts.finish_attach(
                conn, account_id, box.seal(token), channel_id, clock.now()
            )
            print(f"attached account {account_id}")
            print(f"identify returned a channel id: {channel_id is not None}")
            return 0
    finally:
        conn.close()


async def revoke(account_id: int) -> int:
    s = get_settings()
    conn = db.connect(s.pool_db_path)
    box = TokenBox(s.pool_token_key)
    try:
        row = conn.execute(
            "SELECT owner, token FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if row is None or row["owner"] != OWNER or row["token"] is None:
            print(f"no attached proof account {account_id}", file=sys.stderr)
            return 1
        token = box.open(row["token"])
        async with httpx.AsyncClient(timeout=20) as http:
            google = GoogleClient(http)
            first = await google.refresh(token)
            if not isinstance(first, Ok):
                print("refresh before revoke did not succeed; aborting", file=sys.stderr)
                return 1
            print("refresh before revoke: ok")
            if first.new_token is not None:
                token = first.new_token
            accepted = await google.revoke(token)
            print(f"revoke accepted: {accepted}")
            second = await google.refresh(token)
        if isinstance(second, Refused) and not accepted:
            print("INCONCLUSIVE: revoke call not accepted, yet refresh is refused", file=sys.stderr)
            return 2
        if isinstance(second, Refused):
            print("REVOKED: refresh now refused")
            accounts.mark_removed(conn, account_id, OWNER, clock.now())
            accounts.scrub(conn, account_id)
            return 0
        if isinstance(second, Ok):
            print("NOT REVOKED: refresh still works")
            return 1
        print("INCONCLUSIVE: Google gave no verdict on the second refresh", file=sys.stderr)
        return 2
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="first_proof.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="step", required=True)
    sub.add_parser("attach", help="start a device flow and store the account")
    rv = sub.add_parser("revoke", help="revoke the account's token and verify")
    rv.add_argument("account_id", type=int)
    args = ap.parse_args(argv)
    if args.step == "attach":
        return asyncio.run(attach())
    return asyncio.run(revoke(args.account_id))


if __name__ == "__main__":
    sys.exit(main())
