# src/api_keys.py - API keys for clients of the HTTP transport
"""Who is calling over HTTP, and what that caller may do.

Each client gets its own key. Only a SHA-256 of the key is stored: keys are 256
random bits, so a slow password hash would add cost without adding safety. A key
carries a tool profile and, optionally, the NAS units it may reach.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.types import ASGIApp, Receive, Scope, Send

from secure_store import JsonStore, StoreError

logger = logging.getLogger(__name__)

KEY_PREFIX = "smcp_"
# Ordered from least to most access.
PROFILES = ("read_only", "no_destructive", "full")
# Where the middleware leaves the caller for the tool handlers. The entry is
# always present on a request that passed it; None means an anonymous caller.
SCOPE_KEY = "synology_mcp.client"


@dataclass(frozen=True)
class Client:
    """An authenticated API key."""

    id: str
    name: str
    profile: str
    # None reaches every configured NAS.
    nas: Optional[tuple[str, ...]] = None


# The caller of the tool call being handled, for the audit trail and for the
# tools that report on the server itself.
current_client: ContextVar[Optional[Client]] = ContextVar("current_client", default=None)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ApiKeyStore:
    """Keys on disk, re-read when the file changes so a revoke needs no restart."""

    def __init__(self, path: Path, *, always_require: bool = False) -> None:
        self._store = JsonStore(path)
        self._always_require = always_require
        self._lock = threading.Lock()
        self._stamp: Optional[tuple[int, ...]] = None
        #: The file was there once, read or written by this process. If it is
        #: gone later, it was lost, and nobody may be let in without a key.
        self._existed = False
        self._clients: dict[str, Client] = {}
        self._required = False

    # -- reading ---------------------------------------------------------

    def _refresh(self) -> None:
        """Bring the cache up to date; raise StoreError if that is impossible."""
        try:
            info = self._store.path.stat()
            # Mode and owner too: a file opened up to others must be re-checked.
            stamp = (
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_size,
                info.st_ino,
                info.st_mode,
                info.st_uid,
            )
        except FileNotFoundError:
            if self._existed:
                # Keys were in force a moment ago. A vanished file must not
                # quietly turn the server back into an open one.
                raise StoreError(
                    f"{self._store.path} disappeared while the server was running"
                ) from None
            return
        except OSError as exc:
            raise StoreError(f"cannot read {self._store.path}: {exc}") from exc
        if stamp == self._stamp:
            return
        data = self._store.load()
        if not data:
            # Removed since the stat above; a stored file is never empty.
            raise StoreError(f"{self._store.path} disappeared while it was read")
        clients = {}
        try:
            for entry in data.get("keys", []):
                if entry["profile"] not in PROFILES:
                    raise ValueError(f"unknown profile {entry['profile']!r}")
                nas = entry["nas"]
                clients[entry["hash"]] = Client(
                    entry["id"],
                    entry["name"],
                    entry["profile"],
                    None if nas is None else tuple(nas),
                )
            required = data.get("require", False)
            if not isinstance(required, bool):
                raise ValueError("'require' must be true or false")
        except (KeyError, TypeError, ValueError) as exc:
            raise StoreError(f"{self._store.path} is malformed: {exc}") from exc
        self._clients, self._required, self._stamp = clients, required, stamp
        self._existed = True

    @property
    def required(self) -> bool:
        """Whether a request without a key is refused."""
        with self._lock:
            self._refresh()
            return self._always_require or self._required

    def find(self, token: str) -> Optional[Client]:
        with self._lock:
            self._refresh()
            return self._clients.get(_digest(token))

    def entries(self) -> list[dict[str, Any]]:
        """Stored keys without their hashes."""
        data = self._store.load()
        if data:
            self._existed = True
        elif self._existed:
            raise self._lost()
        return [
            {key: value for key, value in entry.items() if key != "hash"}
            for entry in data.get("keys", [])
        ]

    # -- writing ---------------------------------------------------------

    def _lost(self) -> StoreError:
        return StoreError(f"{self._store.path} disappeared while the server was running")

    def _update(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        def checked(data: dict[str, Any]) -> Any:
            # Writing would replace a lost file by one that requires no key.
            if self._existed and not self._store.path.exists():
                raise self._lost()
            return change(data)

        result = self._store.update(checked)
        self._existed = True
        return result

    def create(self, name: str, *, profile: str = "full", nas: Optional[list[str]] = None) -> str:
        """Store a new key and return it. It cannot be shown again."""
        name = name.strip()
        if not name or len(name) > 60 or not name.isprintable():
            raise ValueError("a key name is 1-60 printable characters")
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r}; use one of {', '.join(PROFILES)}")
        if nas is not None and not nas:
            raise ValueError("an empty NAS list would make a key that reaches nothing")
        token = KEY_PREFIX + secrets.token_urlsafe(32)

        def change(data: dict[str, Any]) -> None:
            keys = data.setdefault("keys", [])
            if any(entry["name"].casefold() == name.casefold() for entry in keys):
                raise ValueError(f"a key named '{name}' already exists")
            keys.append(
                {
                    "id": secrets.token_hex(6),
                    "name": name,
                    "profile": profile,
                    "nas": nas,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "hash": _digest(token),
                }
            )

        self._update(change)
        return token

    def revoke(self, name: str) -> bool:
        def change(data: dict[str, Any]) -> bool:
            keys = data.get("keys", [])
            kept = [entry for entry in keys if entry["name"].casefold() != name.strip().casefold()]
            data["keys"] = kept
            return len(kept) != len(keys)

        return bool(self._update(change))

    def rename_nas(self, old: str, new: str) -> None:
        """Keep limited keys working when a NAS gets another name."""

        def change(data: dict[str, Any]) -> None:
            for entry in data.get("keys", []):
                if entry["nas"]:
                    entry["nas"] = [new if name == old else name for name in entry["nas"]]

        self._update(change)

    def set_required(self, required: bool) -> None:
        def change(data: dict[str, Any]) -> None:
            if required and not data.get("keys"):
                raise ValueError("create a key first; otherwise no client could connect")
            data["require"] = required

        self._update(change)


class ApiKeyMiddleware:
    """Identify the caller of every HTTP request, or refuse it."""

    def __init__(self, app: ASGIApp, keys: ApiKeyStore) -> None:
        self.app = app
        self.keys = keys

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # The server has no WebSocket endpoint; never forward one unchecked.
            raise RuntimeError(f"unsupported connection type: {scope['type']}")

        headers = [value for name, value in scope["headers"] if name == b"authorization"]
        scheme, _, token = headers[0].decode("latin-1").partition(" ") if headers else ("", "", "")
        token = token.strip() if scheme.lower() == "bearer" else ""
        try:
            client = self.keys.find(token) if token and len(headers) == 1 else None
            required = self.keys.required
        except StoreError as exc:
            logger.error("Refusing HTTP requests: %s", exc)
            await _refuse(send, 503, "The server cannot read its API keys")
            return
        # A revoked or mistyped key must not fall back to anonymous access, which
        # can be wider than the key ever was. Tokens of other kinds may belong to
        # a reverse proxy in front, so those count as "no key".
        if client is None and (required or token.startswith(KEY_PREFIX)):
            await _refuse(send, 401, "Send Authorization: Bearer <API key>")
            return

        scope = {**scope, SCOPE_KEY: client}
        if client is not None:
            # The SDK ties an MCP session to this identity, so one client cannot
            # continue a session another client opened.
            scope["user"] = AuthenticatedUser(AccessToken(token="", client_id=client.id, scopes=[]))
        await self.app(scope, receive, send)


async def _refuse(send: Send, status: int, message: str) -> None:
    body = json.dumps({"error": message}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
