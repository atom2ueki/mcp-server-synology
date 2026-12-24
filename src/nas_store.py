# src/nas_store.py - NAS accounts the server stores itself, passwords encrypted
"""NAS entries managed through the server instead of settings.json.

The address, user name and options are plain so they can be listed. The password
and the DSM device token are sealed together, bound to the entry's name, address
and user name: editing the address in the file makes the entry unusable rather
than sending the password somewhere else.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from paths import normalize_roots
from secure_store import JsonStore, SecretBox, StoreError

# "default" names the single NAS configured through environment variables.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def clean_url(url: str) -> str:
    """Validate the address a password will be sent to; never guess at a typo."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("the URL must look like https://192.168.1.10:5001")
    if parts.username is not None or parts.query or parts.fragment:
        raise ValueError("the URL must not contain a user name, '?' or '#'")
    port = parts.port  # raises ValueError when it is not a valid port
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))


NAME_RULE = "a NAS name is 1-63 letters, digits, dots, dashes or underscores, and not 'default'"


def usable_name(name: str) -> bool:
    # 'default' already means the NAS from the environment.
    return bool(_NAME.fullmatch(name)) and name.lower() != "default"


class NasStore:
    def __init__(self, data_dir: Path, key_path: Optional[Path] = None) -> None:
        self._store = JsonStore(data_dir / "nas.json")
        self._box = SecretBox(key_path or data_dir / "master.key", check_private=key_path is None)

    @staticmethod
    def _context(name: str, entry: dict[str, Any]) -> list[str]:
        return [name, str(entry["url"]), str(entry["username"])]

    def entries(self) -> dict[str, dict[str, Any]]:
        """Every stored entry without its secrets."""
        found = self._store.load().get("nas", {})
        if not isinstance(found, dict) or not all(isinstance(e, dict) for e in found.values()):
            raise StoreError(f"{self._store.path} has an unexpected shape")
        return {
            name: {key: value for key, value in entry.items() if key != "secrets"}
            for name, entry in found.items()
        }

    def nas_config(self, name: str) -> dict[str, Any]:
        """One entry in the shape `SynologyConfig.nas_configs` uses, decrypted."""
        stored = self._store.load().get("nas", {})
        try:
            entry = stored[name]
            secret = self._box.open(entry["secrets"], self._context(name, entry))
            roots = entry.get("filestation_write_paths")
            return {
                "base_url": entry["url"],
                "username": entry["username"],
                "password": secret["password"],
                "verify_ssl": bool(entry["verify_ssl"]),
                "filestation_write_paths": None if roots is None else normalize_roots(roots),
                "note": entry.get("note", ""),
                "otp_code": None,
                "device_id": secret.get("device_id"),
            }
        except KeyError as exc:
            raise StoreError(f"NAS '{name}' is missing {exc}") from exc

    def add(
        self,
        name: str,
        *,
        url: str,
        username: str,
        password: str,
        verify_ssl: bool,
        device_id: Optional[str] = None,
        write_paths: Optional[list[str]] = None,
        note: str = "",
    ) -> None:
        if not usable_name(name):
            raise ValueError(NAME_RULE)
        entry = self._entry(url, username, verify_ssl, write_paths, note)

        def change(data: dict[str, Any]) -> None:
            stored = data.setdefault("nas", {})
            if name in stored:
                raise ValueError(f"NAS '{name}' already exists")
            self._put(stored, name, entry, password, device_id)

        self._store.update(change)

    def replace(
        self,
        name: str,
        *,
        url: str,
        username: str,
        password: str,
        verify_ssl: bool,
        device_id: Optional[str] = None,
        write_paths: Optional[list[str]] = None,
        note: str = "",
    ) -> None:
        """Change a stored account as one step; its name stays."""
        entry = self._entry(url, username, verify_ssl, write_paths, note)

        def change(data: dict[str, Any]) -> None:
            stored = data.get("nas", {})
            if name not in stored:
                raise ValueError(f"no stored NAS named '{name}'")
            self._put(stored, name, entry, password, device_id)

        self._store.update(change)

    @staticmethod
    def _entry(
        url: str, username: str, verify_ssl: bool, write_paths: Optional[list[str]], note: str
    ) -> dict[str, Any]:
        if not username:
            raise ValueError("a NAS needs a user name and a password")
        entry: dict[str, Any] = {
            "url": clean_url(url),
            "username": username,
            "verify_ssl": verify_ssl,
            "note": note,
        }
        if write_paths is not None:  # an empty list overrides the global limit
            entry["filestation_write_paths"] = list(normalize_roots(write_paths))
        return entry

    def _put(
        self,
        stored: dict[str, Any],
        name: str,
        entry: dict[str, Any],
        password: str,
        device_id: Optional[str],
    ) -> None:
        if not password:
            raise ValueError("a NAS needs a user name and a password")
        same = [n for n, other in stored.items() if n != name and other["url"] == entry["url"]]
        if same:
            raise ValueError(f"NAS '{same[0]}' already uses {entry['url']}")
        self._check_key(stored)
        # A new key would leave the entries sealed with a lost one unreadable
        # while looking healthy, so only the first entry may create it.
        entry["secrets"] = self._box.seal(
            {"password": password, "device_id": device_id},
            self._context(name, entry),
            create_key=not stored,
        )
        stored[name] = entry

    def _check_key(self, stored: dict[str, Any]) -> None:
        """Refuse to seal with a key that opens none of the stored entries.

        Entries under two different keys could never be read together again.
        """
        error = None
        for name, entry in stored.items():
            try:
                self._box.open(entry["secrets"], self._context(name, entry))
                return
            except (StoreError, KeyError) as exc:
                error = exc
        if error is not None:
            raise StoreError(
                f"the master key does not open the stored NAS accounts ({error}). "
                "Restore the right key, or remove those accounts first."
            ) from error

    def set_device_id(self, name: str, device_id: str, *, url: str, username: str) -> None:
        """Save a token for the account that logged in, not a later one of that name."""

        def change(data: dict[str, Any]) -> None:
            entry = data.get("nas", {}).get(name)
            if entry is None:
                raise StoreError(f"NAS '{name}' is not stored")
            if (entry["url"], entry["username"]) != (url, username):
                raise StoreError(f"NAS '{name}' was replaced since this server started")
            context = self._context(name, entry)
            secret = self._box.open(entry["secrets"], context)
            entry["secrets"] = self._box.seal(
                {**secret, "device_id": device_id}, context, create_key=False
            )

        self._store.update(change)

    def remove(self, name: str) -> bool:
        return bool(self._store.update(lambda data: data.get("nas", {}).pop(name, None)))
