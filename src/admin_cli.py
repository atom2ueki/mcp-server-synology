# src/admin_cli.py - Manage API keys and stored NAS accounts from a shell
"""`synology-mcp keys ...` and `synology-mcp nas ...`."""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Optional, Sequence

from api_keys import PROFILES, ApiKeyStore
from auth import SynologyAuth
from config import config
from nas_store import clean_url
from secure_store import StoreError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synology-mcp", description="Without arguments, starts the server."
    )
    areas = parser.add_subparsers(dest="area", required=True)

    keys = areas.add_parser("keys", help="API keys for HTTP clients")
    actions = keys.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="create a key and print it once")
    add.add_argument("name", help="the client it is for, e.g. claude-mac")
    add.add_argument("--profile", choices=PROFILES, default="full")
    add.add_argument(
        "--nas", action="append", metavar="NAME", help="limit to this NAS; repeat for more"
    )
    actions.add_parser("list", help="show the keys, without their values")
    revoke = actions.add_parser("revoke", help="stop accepting a key at once")
    revoke.add_argument("name")
    require = actions.add_parser("require", help="refuse HTTP requests without a key")
    require.add_argument("state", choices=("on", "off"))

    nas = areas.add_parser("nas", help="NAS accounts, stored with encrypted passwords")
    actions = nas.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="log in once to check the account, then store it")
    add.add_argument("name", help="the nas_name clients will use, e.g. home")
    add.add_argument("--url", required=True, help="e.g. https://192.168.1.10:5001")
    add.add_argument("--username", required=True, help="an account made only for this server")
    add.add_argument("--otp", action="store_true", help="ask for a 2FA code")
    add.add_argument("--verify-ssl", action=argparse.BooleanOptionalAction, default=config.verify_ssl)
    add.add_argument(
        "--write-path", action="append", metavar="PATH", help="allow writes only below this path"
    )
    add.add_argument("--note", default="")
    actions.add_parser("list", help="show the stored NAS accounts, without passwords")
    remove = actions.add_parser("remove", help="forget a stored NAS account")
    remove.add_argument("name")
    return parser


def _keys(args: argparse.Namespace) -> int:
    store = ApiKeyStore(config.data_dir / "api_keys.json", always_require=config.require_api_key)
    if args.action == "add":
        known = config.get_nas_names() or ["default"]
        unknown = [name for name in args.nas or [] if name not in known]
        if unknown:
            raise ValueError(f"no NAS named {', '.join(unknown)}; configured: {', '.join(known)}")
        token = store.create(args.name, profile=args.profile, nas=args.nas)
        print(f"API key for {args.name}. It is not stored and cannot be shown again:", file=sys.stderr)
        print(token)
        if not store.required:
            print("Requests without a key still work; see: keys require on", file=sys.stderr)
    elif args.action == "list":
        for entry in store.entries():
            nas = "every NAS" if entry["nas"] is None else ", ".join(entry["nas"])
            print(f"{entry['name']}\t{entry['profile']}\t{nas}\tcreated {entry['created_at']}")
        print(f"Key required: {'yes' if store.required else 'no'}", file=sys.stderr)
    elif args.action == "revoke":
        if not store.revoke(args.name):
            raise ValueError(f"no key named '{args.name}'")
        print(f"Revoked {args.name}")
    else:
        store.set_required(args.state == "on")
        print(f"Key required: {'yes' if store.required else 'no'}")
        if args.state == "on" and not config.require_api_key:
            print(
                "Also set MCP_REQUIRE_API_KEY=true, so a lost key file cannot reopen the server.",
                file=sys.stderr,
            )
    return 0


def _read_secret(prompt: str) -> str:
    """Ask on a terminal, or read a line from a pipe. Never an argument: those
    are visible in the process list and the shell history."""
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return sys.stdin.readline().rstrip("\r\n")


def _nas(args: argparse.Namespace) -> int:
    store = config.nas_store
    if args.action == "add":
        if args.name in config.nas_configs:
            raise ValueError(f"NAS '{args.name}' is already configured")
        url = clean_url(args.url)
        for name, entry in config.nas_configs.items():
            if clean_url(entry["base_url"]) == url:
                raise ValueError(f"NAS '{name}' already uses {url}")
        password = _read_secret(f"Password for {args.username}: ")
        otp_code = _read_secret("2FA code: ").strip() if args.otp else None
        auth = SynologyAuth(url, verify_ssl=args.verify_ssl)
        result = auth.login(args.username, password, otp_code=otp_code)
        if not result.get("success"):
            code = result.get("error", {}).get("code", "unknown")
            hint = " (this account needs --otp)" if code == 403 and not otp_code else ""
            raise ValueError(f"the NAS refused the login: {code}{hint}. Nothing was stored.")
        data = result["data"]
        device_id: Optional[str] = (data.get("did") or data.get("device_id")) if otp_code else None
        logged_out = auth.logout(data["sid"]).get("success")
        only_env_nas = not config.nas_configs and config.has_synology_credentials()
        store.add(
            args.name,
            url=url,
            username=args.username,
            password=password,
            verify_ssl=args.verify_ssl,
            device_id=device_id,
            write_paths=args.write_path,
            note=args.note,
        )
        print(f"Stored {args.name}. Restart the server to use it.")
        if not logged_out:
            print("Could not end the test session; DSM will expire it.", file=sys.stderr)
        if otp_code and not device_id:
            print("DSM returned no device token; the next login will need a 2FA code.", file=sys.stderr)
        if only_env_nas:
            print(
                "SYNOLOGY_URL is ignored once a named NAS exists; add that NAS here too.",
                file=sys.stderr,
            )
    elif args.action == "list":
        for name, entry in store.entries().items():
            print(f"{name}\t{entry['url']}\t{entry['username']}\t{entry.get('note', '')}")
    else:
        if not store.remove(args.name):
            raise ValueError(f"no stored NAS named '{args.name}'")
        print(f"Removed {args.name}. Restart the server to disconnect it.")
        if args.name in config.overridden_nas:
            print(
                f"settings.json also defines '{args.name}'. After a restart that account is used, "
                "also by API keys limited to this name. Remove it there too if you do not want that.",
                file=sys.stderr,
            )
    return 0


def run(argv: Sequence[str]) -> int:
    args = _parser().parse_args(argv)
    try:
        return _keys(args) if args.area == "keys" else _nas(args)
    except (StoreError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
