"""The portal's one account, its sessions, and the brakes on guessing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Optional

from secure_store import JsonStore

logger = logging.getLogger(__name__)

SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 10
_MAX_SESSIONS = 100


class DeniedError(Exception):
    """A wrong password or setup code. Not an OSError, which the store handles."""


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32
    )


class PortalAccount:
    """Sessions live in memory: a restart signs everyone out."""

    def __init__(self, path: Path) -> None:
        self._store = JsonStore(path)
        self._lock = threading.Lock()
        # Each check needs 32 MiB, so guesses in parallel must not pile up.
        self._hashing = threading.Semaphore(2)
        self._sessions: dict[str, tuple[float, str]] = {}
        self._announced = False

    def _admin(self) -> Optional[dict[str, Any]]:
        return self._store.load().get("admin")

    @property
    def username(self) -> Optional[str]:
        admin = self._admin()
        return admin["username"] if admin else None

    # -- first use --------------------------------------------------------

    def needs_setup(self) -> bool:
        """Whether an account must be created; says once where the code is.

        Without a code, whoever on the network opened the page first would own
        the server. The log names the command, not the code: a client may read
        container logs with a read-only API key.
        """
        if self._admin():
            self._announced = False
            return False
        if not self._announced:
            self._announced = True
            logger.warning(
                "The portal has no account yet. Get the setup code with: "
                "python main.py portal setup-code"
            )
        return True

    def setup_code(self) -> str:
        """The code that allows creating the account; made on first use."""

        def change(data: dict[str, Any]) -> str:
            if data.get("admin"):
                raise ValueError("the portal already has an account; 'portal reset' removes it")
            return data.setdefault("setup_code", "-".join(secrets.token_hex(3) for _ in range(3)))

        return self._store.update(change)

    def create(self, code: str, username: str, password: str) -> dict[str, str]:
        username = username.strip()
        if not username or len(username) > 60 or not username.isprintable():
            raise ValueError("Choose a user name of 1-60 characters")
        self._check_new_password(password)

        def check(data: dict[str, Any]) -> None:
            if data.get("admin"):
                raise DeniedError("The portal already has an account")
            expected = data.get("setup_code")
            if not expected or not hmac.compare_digest(
                code.strip().lower().encode(), expected.encode()
            ):
                raise DeniedError("That is not the setup code")

        # Before the slow hash, and again when nobody else can write.
        check(self._store.load())
        admin = self._record(username, password)

        def change(data: dict[str, Any]) -> None:
            check(data)
            del data["setup_code"]
            data["admin"] = admin

        self._store.update(change)
        return admin

    def reset(self) -> None:
        def change(data: dict[str, Any]) -> None:
            data.pop("admin", None)
            data.pop("setup_code", None)

        self._store.update(change)

    # -- password ---------------------------------------------------------

    @staticmethod
    def _check_new_password(password: str) -> None:
        if not MIN_PASSWORD <= len(password) <= 1000:
            raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters")

    def _record(self, username: str, password: str) -> dict[str, str]:
        salt = secrets.token_bytes(16)
        with self._hashing:
            digest = _scrypt(password, salt)
        return {
            "username": username,
            "salt": base64.b64encode(salt).decode(),
            "hash": base64.b64encode(digest).decode(),
        }

    def verify(self, username: str, password: str) -> Optional[dict[str, str]]:
        """The account these belong to, for `open_session`; None if they are wrong."""
        admin = self._admin()
        if not admin or len(password) > 1000:
            return None
        with self._hashing:
            digest = _scrypt(password, base64.b64decode(admin["salt"]))
        # Both checked every time, so the answer does not tell which was wrong.
        same_password = hmac.compare_digest(digest, base64.b64decode(admin["hash"]))
        same_name = hmac.compare_digest(username.strip().encode(), admin["username"].encode())
        return admin if same_password and same_name else None

    def change_password(self, current: str, new: str) -> dict[str, str]:
        old = self.verify(self.username or "", current)
        if not old:
            raise DeniedError("The current password is wrong")
        self._check_new_password(new)
        admin = self._record(old["username"], new)

        def change(data: dict[str, Any]) -> None:
            # `portal reset` may have removed the account since the check.
            if data.get("admin") != old:
                raise DeniedError("The account was changed in the meantime")
            data["admin"] = admin

        self._store.update(change)
        return admin

    # -- sessions ---------------------------------------------------------

    def open_session(self, admin: dict[str, str]) -> str:
        """A session for the account that was checked, even if it changed since."""
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            live = {k: v for k, v in self._sessions.items() if v[0] > now}
            while len(live) >= _MAX_SESSIONS:
                live.pop(next(iter(live)))
            live[self._key(token)] = (now + SESSION_SECONDS, admin["hash"])
            self._sessions = live
        return token

    def session_user(self, token: str) -> Optional[str]:
        with self._lock:
            found = self._sessions.get(self._key(token))
        admin = self._admin()
        # Tied to the password hash: changing or resetting it ends every session.
        if not found or not admin or found[0] <= time.monotonic() or found[1] != admin["hash"]:
            return None
        return admin["username"]

    def close_session(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(self._key(token), None)

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()


class Throttle:
    """Five wrong guesses from an address, then waits that double up to a minute.

    Not longer: behind a proxy or Docker everyone shares one address, and a
    stranger could otherwise keep the owner out. A minute per guess is enough
    against guessing a password of ten characters.
    """

    FREE = 5

    def __init__(self) -> None:
        self._failures: dict[str, tuple[int, float]] = {}

    def wait(self, address: str) -> int:
        _, until = self._failures.get(address, (0, 0.0))
        return max(0, round(until - time.monotonic() + 0.5))

    def failed(self, address: str) -> None:
        count = self._failures.pop(address, (0, 0.0))[0] + 1
        delay = min(60, 15 * 2 ** min(count - self.FREE, 2)) if count >= self.FREE else 0
        if len(self._failures) >= 1000:
            self._failures.pop(next(iter(self._failures)))
        self._failures[address] = (count, time.monotonic() + delay)

    def succeeded(self, address: str) -> None:
        self._failures.pop(address, None)
