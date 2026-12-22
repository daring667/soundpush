"""CLI bootstrap for SoundPush multi-user administrators.

Public registration never creates an administrator. The instance owner runs
this command once (or later to add another administrator):

    python -m soundpush admin create --username owner
    python -m soundpush.admin_cli create --username owner --password-stdin

The password is read from a terminal prompt, SOUNDPUSH_ADMIN_PASSWORD, or
stdin; it is never printed and never stored in repository files.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from .services.users import UserStore, UserStoreError


def _data_dir(value: str | None) -> Path:
    if value:
        return Path(value).expanduser()
    return Path(os.getenv("SOUNDPUSH_DATA_DIR") or "data")


def _read_password(args) -> str:
    if args.password_stdin:
        return sys.stdin.read().rstrip("\r\n")
    env_password = os.getenv("SOUNDPUSH_ADMIN_PASSWORD")
    if env_password:
        return env_password
    if not sys.stdin.isatty():
        raise SystemExit("Provide the password with --password-stdin, SOUNDPUSH_ADMIN_PASSWORD, or a terminal prompt.")
    first = getpass.getpass("Administrator password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise SystemExit("Passwords do not match.")
    return first


def create_admin(data_dir: str | None, username: str, password: str, display_name: str | None = None) -> dict:
    store = UserStore(_data_dir(data_dir))
    return store.create_admin(username, password, display_name=display_name)


def main(argv=None) -> int:
    load_dotenv()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "bootstrap-admin":
        argv = ["create", *argv[1:]]
    parser = argparse.ArgumentParser(prog="soundpush admin", description="Manage SoundPush administrators.")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="Create an administrator account.")
    create.add_argument("--username", required=True)
    create.add_argument("--display-name", default=None)
    create.add_argument("--data-dir", default=None, help="Data directory (default: SOUNDPUSH_DATA_DIR or ./data)")
    create.add_argument("--password-stdin", action="store_true", help="Read the password from stdin")
    args = parser.parse_args(argv)
    if args.command == "create":
        try:
            user = create_admin(args.data_dir, args.username, _read_password(args), args.display_name)
        except UserStoreError as exc:
            print(f"Could not create administrator: {exc}", file=sys.stderr)
            return 1
        print(f"Created administrator '{user['username']}' ({user['id']}).")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
