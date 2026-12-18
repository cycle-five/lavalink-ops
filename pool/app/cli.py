"""``python -m app.cli node add|list|revoke``."""

import argparse
import asyncio
import sys

from . import account_cli, clock, db, deps, nodes
from .config import get_settings
from .crypto import TokenBox
from .google import GoogleClient


async def _run_account(conn, args) -> int:
    s = get_settings()
    box = TokenBox(s.pool_token_key)
    try:
        http = deps.make_google_http(s, timeout=20)
    except deps.ProxyRequired as e:
        print(str(e), file=sys.stderr)
        return 1
    async with http:
        google = GoogleClient(http)
        if args.cmd == "attach":
            return await account_cli.attach(
                conn, google, box, args.label, s.pool_max_accounts_per_donor,
                clock.now, asyncio.sleep,
            )
        return await account_cli.remove(conn, google, box, args.id, clock.now)


def main(argv: list[str] | None = None, db_path: str | None = None) -> int:
    ap = argparse.ArgumentParser(prog="app.cli")
    sub = ap.add_subparsers(dest="group", required=True)
    node = sub.add_parser("node").add_subparsers(dest="cmd", required=True)
    node.add_parser("add").add_argument("name")
    node.add_parser("list")
    node.add_parser("revoke").add_argument("name")
    acct = sub.add_parser("account").add_subparsers(dest="cmd", required=True)
    acct.add_parser("attach", help="link a Google account by device flow").add_argument("label")
    acct.add_parser("list", help="list all accounts, never tokens")
    acct.add_parser("remove", help="revoke at Google and scrub").add_argument("id", type=int)
    args = ap.parse_args(argv)

    conn = db.connect(db_path or get_settings().pool_db_path)
    try:
        if args.group == "account":
            if args.cmd == "list":
                return account_cli.list_accounts(conn)
            return asyncio.run(_run_account(conn, args))
        if args.cmd == "add":
            try:
                token = nodes.create(conn, args.name, clock.now())
            except nodes.DuplicateNode:
                print(f"node {args.name!r} already exists", file=sys.stderr)
                return 1
            print("Node token (shown once, store it now):")
            print(token)
        elif args.cmd == "list":
            for n in nodes.list_all(conn):
                state = "revoked" if n["revoked_at"] else "active"
                print(f"{n['id']}\t{n['name']}\t{state}")
        else:
            if not nodes.revoke(conn, args.name, clock.now()):
                print(f"no active node {args.name!r}", file=sys.stderr)
                return 1
            print(f"revoked {args.name}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
