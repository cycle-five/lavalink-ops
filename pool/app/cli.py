"""``python -m app.cli node add|list|revoke``."""

import argparse
import sys

from . import clock, db, nodes
from .config import get_settings


def main(argv: list[str] | None = None, db_path: str | None = None) -> int:
    ap = argparse.ArgumentParser(prog="app.cli")
    sub = ap.add_subparsers(dest="group", required=True)
    node = sub.add_parser("node").add_subparsers(dest="cmd", required=True)
    node.add_parser("add").add_argument("name")
    node.add_parser("list")
    node.add_parser("revoke").add_argument("name")
    args = ap.parse_args(argv)

    conn = db.connect(db_path or get_settings().pool_db_path)
    try:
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
