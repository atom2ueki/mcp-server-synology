# src/secure_store.py - Private files for state the server writes itself
"""Small JSON files only the server's own user may read, and encryption for secrets.

`settings.json` is written by the operator and often mounted read-only. API keys
and stored NAS accounts are written by the server, so they live in a separate
data directory (`MCP_DATA_DIR`).
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import stat
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from Crypto.Cipher import AES
from filelock import FileLock

FORMAT_VERSION = 1


class StoreError(RuntimeError):
    """A private file cannot be read, trusted, or written."""


def _check_private(path: Path) -> None:
    """Refuse a file another local user owns or can read."""
    if os.name == "nt":
        # The audit settings.json gets. Imported late: config imports this module.
        from config import SynologyConfig

        path.stat()  # a missing file is not a permission problem
        if not SynologyConfig.__new__(SynologyConfig)._check_windows_file_permissions(path):
            raise StoreError(f"{path} is not private to this user; see the log")
        return
    if not hasattr(os, "getuid"):
        return
    info = path.stat()
    if info.st_uid != os.getuid():
        raise StoreError(f"{path} is owned by a different user (uid={info.st_uid})")
    if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise StoreError(f"{path} is accessible to other users; run: chmod 600 {path}")


class JsonStore:
    """One JSON object on disk: private, locked for writers, replaced atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        """Return the stored object, or `{}` when the file does not exist."""
        try:
            _check_private(self.path)
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise StoreError(f"cannot read {self.path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION:
            raise StoreError(f"{self.path} is not a version {FORMAT_VERSION} store")
        return data

    def update(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Load, apply `change` in place, and write back, as one locked step."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with FileLock(str(self.path) + ".lock", timeout=10, mode=0o600):
                data = self.load() or {"version": FORMAT_VERSION}
                result = change(data)
                self._write(data)
                return result
        except OSError as exc:  # filelock.Timeout is an OSError too
            raise StoreError(
                f"cannot write {self.path}: {exc}. Set MCP_DATA_DIR to a writable directory."
            ) from exc

    def _write(self, data: dict[str, Any]) -> None:
        # mkstemp creates the file 0600, so it is never briefly readable.
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(data, tmp_file, indent=2)
                tmp_file.write("\n")
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise


class SecretBox:
    """AES-256-GCM with a random master key kept in its own file.

    This protects a leaked data file or backup that does not include the key. It
    does not protect against someone who controls this host: the server needs the
    key to log in, so whoever can act as the server has it too.
    """

    _PREFIX = "v1"

    def __init__(self, key_path: Path, *, check_private: bool = True) -> None:
        self.key_path = key_path
        # A key file the operator names may be a mounted secret, which Docker
        # and Kubernetes present as root-owned and world-readable.
        self._check = check_private

    def _key(self, *, create: bool) -> bytes:
        key = self._read_key()
        if key is None and create:
            self.key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StoreError(f"cannot create the master key {self.key_path}: {exc}") from exc
            else:
                with os.fdopen(fd, "wb") as key_file:
                    key_file.write(base64.b64encode(secrets.token_bytes(32)))
                    key_file.flush()
                    os.fsync(key_file.fileno())
            key = self._read_key()
        if key is None:
            raise StoreError(f"the master key {self.key_path} is missing")
        return key

    def _read_key(self) -> Optional[bytes]:
        try:
            if self._check:
                _check_private(self.key_path)
            key = base64.b64decode(self.key_path.read_bytes().strip(), validate=True)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise StoreError(f"cannot read the master key {self.key_path}: {exc}") from exc
        if len(key) != 32:
            raise StoreError(f"{self.key_path} is not a master key (32 random bytes, base64)")
        return key

    def seal(self, value: dict[str, Any], context: list[str], *, create_key: bool = True) -> str:
        """Encrypt `value`; it only opens again with the same `context`."""
        cipher = AES.new(self._key(create=create_key), AES.MODE_GCM, nonce=secrets.token_bytes(12))
        cipher.update(json.dumps(context).encode())
        body, tag = cipher.encrypt_and_digest(json.dumps(value).encode())
        packed = base64.b64encode(cipher.nonce + tag + body).decode()
        return f"{self._PREFIX}.{packed}"

    def open(self, sealed: str, context: list[str]) -> dict[str, Any]:
        """Decrypt; raise StoreError if the key, data or context do not match."""
        key = self._key(create=False)
        try:
            prefix, packed = sealed.split(".", 1)
            if prefix != self._PREFIX:
                raise ValueError("unknown format")
            raw = base64.b64decode(packed, validate=True)
            cipher = AES.new(key, AES.MODE_GCM, nonce=raw[:12])
            cipher.update(json.dumps(context).encode())
            value = json.loads(cipher.decrypt_and_verify(raw[28:], raw[12:28]))
        except (AttributeError, ValueError) as exc:
            raise StoreError("cannot decrypt a stored secret (wrong master key or changed data)") from exc
        if not isinstance(value, dict):
            raise StoreError("a stored secret has an unexpected shape")
        return value
