# src/audit.py - Append-only audit trail for MCP tool calls
"""One JSON line per tool call, written before the next call starts.

Why this exists: DSM's Log Center is the authoritative record of what happened
on the NAS, but reading it needs an admin account, and the MCP account is
deliberately not admin (`SYNO.Core.SyslogClient.Log` answers error 105). An
operator asking "what did the agent do at 20:17?" then has to reconstruct the
timeline from session transcripts -- hours of work that one grep should answer.

The record is deliberately boring and self-contained:

    {"ts": "...", "event": "tool_call", "run": "<uuid>", "pid": 7,
     "tool": "delete", "risk": "destructive", "target": "/media/library/x",
     "args": {...redacted...}, "outcome": "ok", "duration_ms": 41}

Failure policy follows the OWASP agent guidance (fail closed for high-impact
actions, best effort otherwise):

* **Before** a DESTRUCTIVE tool runs, `ensure_writable()` proves the trail can
  be opened and a required `tool_intent` record is written and flushed.
  If either fails, the call is refused before execution.
* **After** any call, `record()` is best effort. The action already ran; losing
  the line must not turn a success into an error the caller can misinterpret.
  The gap is reported on stderr.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from filelock import FileLock, Timeout

from api_keys import current_client

logger = logging.getLogger(__name__)

# Argument names whose *values* must never reach the trail. Matched as a full
# key name (case-insensitive), not a substring: `session_timeout` is not a
# secret, `session` is.
_SECRET_KEY = re.compile(
    r"^(passwd|password|passphrase|secret|token|otp|otp_code|api[_-]?key|"
    r"authorization|chap_password|sid|_sid|session_id|session|syno_token|synotoken|"
    r"confirm_token|device_id|did|credentials|secrets)$",
    re.IGNORECASE,
)

def is_secret_key(name: str) -> bool:
    """True when an argument *name* marks its value as a credential.

    Single source for every log surface in this process: the audit trail and
    the bridge's DEBUG frames both mask through here, so the two cannot drift
    apart -- the duplication this replaced was two hand-maintained lists.
    """
    return bool(_SECRET_KEY.match(str(name)))

# One argument value is truncated to this many characters. `create_file` takes
# a whole payload; the trail records that it was written, not a copy of it.
MAX_VALUE_CHARS = 512
MAX_ARGS_CHARS = 16_000
MAX_ARG_CHARS = 2_000  # each, once the whole is over that limit

# Credentials embedded in a URL (ftp://user:pass@host, https://token@host). The
# Download Station and reverse-proxy tools accept such URIs verbatim.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/@\s]+)@")

# Keys that identify "what was touched", in priority order.
_TARGET_KEYS = (
    "path",
    "folder_path",
    "file_path",
    "remote_path",
    "source_path",
    "destination_path",
    "share_path",
    "target_path",
    "target",
)

# How long a successful writability probe is trusted, so a burst of destructive
# calls does not open the file once per call.
_PROBE_TTL_SECONDS = 30.0


def _tighten_mode(fd: int) -> None:
    """Force 0600 on an open audit file where the platform can.

    ``os.fchmod`` does not exist on Windows before Python 3.13, and even there
    it only toggles the read-only flag, so skipping it loses nothing.
    """
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)


class AuditUnavailableError(RuntimeError):
    """The audit trail cannot be written; destructive calls must be refused."""


def redact(value: Any, *, key: str = "") -> Any:
    """Return a JSON-safe copy of `value` with secrets masked and long strings cut.

    Recurses through dicts and lists. Masking is by key name, with one
    structural exception: a ``{name, value}`` record (the shape of
    `custom_headers` entries) masks its *value* when the sibling *name* is a
    credential name, because neither key alone matches the pattern -- a bearer
    token supplied as ``{"name": "Authorization", "value": "Bearer ..."}``
    would otherwise reach the trail in plaintext.

    A password passed as an unnamed positional value is still not covered --
    no MCP tool takes arguments positionally, and the alternative (value
    sniffing) produces false positives on ordinary strings like paths.
    """
    if isinstance(value, dict):
        named_secret = "name" in value and is_secret_key(str(value["name"]))
        return {
            str(k): (
                "***"
                if is_secret_key(str(k)) or (named_secret and str(k) == "value")
                else redact(v, key=str(k))
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, key=key) for item in value]
    if isinstance(value, str):
        value = _URL_USERINFO.sub(r"\1***@", value)
        if len(value) > MAX_VALUE_CHARS:
            return value[:MAX_VALUE_CHARS] + f"...({len(value)} chars)"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)[:MAX_VALUE_CHARS]


def target_of(arguments: dict[str, Any]) -> Optional[str]:
    """The path-like argument a call acted on, if it named one."""
    for key in _TARGET_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _tail(path: Path, max_bytes: int = 16 * 1024 * 1024) -> list[bytes]:
    """The last complete lines of a file; nothing when it does not exist."""
    try:
        with open(path, "rb") as log:
            size = log.seek(0, os.SEEK_END)
            start = max(0, size - max_bytes)
            log.seek(start)
            lines = log.read(max_bytes).splitlines()
    except FileNotFoundError:
        return []
    return lines[1:] if start else lines


def _bounded(arguments: dict[str, Any]) -> dict[str, Any]:
    """Redacted arguments, cut to a size one record may have.

    Each string is already cut, but not their number, and one huge line would
    push the records before it out of sight. The first arguments are kept, so
    the caller puts the ones that say what was touched in front.
    """
    size = len(json.dumps(arguments, ensure_ascii=False))
    if size <= MAX_ARGS_CHARS:
        return arguments
    kept: dict[str, Any] = {}
    room = MAX_ARGS_CHARS
    for key, value in arguments.items():
        text = json.dumps(value, ensure_ascii=False)
        if len(text) > MAX_ARG_CHARS:
            value = f"{text[:MAX_ARG_CHARS]}...({len(text)} chars)"
        room -= len(json.dumps({key[:64]: value}, ensure_ascii=False))
        if room < 0:
            break
        kept[key[:64]] = value
    kept["_shortened_from_chars"] = size
    return kept


class AuditLog:
    """Append-only JSONL writer with size-based rotation."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        enabled: bool = True,
        max_bytes: int = 10 * 1024 * 1024,
        keep: int = 5,
        run_id: str = "",
    ) -> None:
        self.path = Path(path).expanduser()
        self.enabled = enabled
        self.max_bytes = max(0, int(max_bytes))
        self.keep = max(1, int(keep))
        self.run_id = run_id
        self._lock = threading.Lock()
        self._probe_ok_until = 0.0

    # -- writing ---------------------------------------------------------

    def record(
        self,
        *,
        tool: str,
        arguments: dict[str, Any],
        outcome: str,
        duration_ms: Optional[float],
        risk: str,
        error: str = "",
        event: str = "tool_call",
        extra: Optional[dict[str, Any]] = None,
        required: bool = False,
    ) -> None:
        """Append a record; required intent records fail before an action runs.

        `duration_ms` is `None` for a record that is not a timed call -- an
        intent marker written before the action, or a refusal decided before
        anything ran. `0` would read as "took no time" and a clock reading as
        an absurd duration, so an unmeasured duration is null and nothing else.
        """
        if not self.enabled:
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            "run": self.run_id,
            "pid": os.getpid(),
            "tool": tool[:MAX_VALUE_CHARS],
            "risk": risk,
            "target": (target_of(arguments) or "")[:MAX_ARGS_CHARS] or None,
            "args": _bounded(redact(arguments)),
            "outcome": outcome,
            "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        }
        client = current_client.get()
        if client is not None:
            entry["client"] = client.name
            entry["client_id"] = client.id
        if error:
            entry["error"] = error[:MAX_VALUE_CHARS]
        for key, value in redact(extra or {}).items():
            entry.setdefault(key, value)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with FileLock(str(self.path) + ".lock", timeout=5, mode=0o600):
                    self._rotate_if_needed(len(line.encode()))
                    self._append(line)
        except (OSError, Timeout) as exc:
            if required:
                raise AuditUnavailableError(f"cannot persist audit intent: {self.path}: {exc}") from exc
            # The action already happened; report the lost audit line without
            # changing what the caller sees.
            logger.error("audit: cannot append to %s: %s", self.path, exc)

    def _append(self, line: str) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            _tighten_mode(fd)  # creation mode does not fix a looser pre-existing file
            data = line.encode("utf-8")
            # A crash mid-write can leave a torn tail; a newline first keeps the
            # next record parseable instead of gluing two JSON lines together.
            try:
                size = os.fstat(fd).st_size
                if size:
                    os.lseek(fd, size - 1, os.SEEK_SET)
                    if os.read(fd, 1) != b"\n":
                        data = b"\n" + data
            except OSError:
                pass
            remaining = memoryview(data)
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError("short audit write")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def _rotate_if_needed(self, incoming: int) -> None:
        if self.max_bytes <= 0:
            return
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size + incoming <= self.max_bytes:
            return
        # audit.jsonl -> audit.jsonl.1 -> ... -> audit.jsonl.<keep>
        oldest = self.path.with_name(f"{self.path.name}.{self.keep}")
        oldest.unlink(missing_ok=True)
        for index in range(self.keep - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if source.exists():
                source.replace(self.path.with_name(f"{self.path.name}.{index + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))

    # -- reading ---------------------------------------------------------

    def recent(self, limit: int, *, changes_only: bool = False) -> list[dict[str, Any]]:
        """The newest records first, from the end of the log and its predecessor.

        An intent record is left out once the outcome of its call is known.
        """
        if not self.path.parent.is_dir():
            return []
        # Both under the lock of the writers: a rotation in between would show
        # the same file twice.
        with self._lock, FileLock(str(self.path) + ".lock", timeout=5, mode=0o600):
            tails = [_tail(self.path), _tail(self.path.with_name(f"{self.path.name}.1"))]
        found: list[dict[str, Any]] = []
        finished: Counter[str] = Counter()
        for lines in tails:
            for line in reversed(lines):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                # Records from before there was a call id are matched by content.
                call = entry.get("call") or json.dumps(
                    [entry.get(k) for k in ("run", "tool", "args")], sort_keys=True
                )
                if entry.get("outcome") != "started":
                    finished[call] += 1
                elif finished[call]:
                    finished[call] -= 1
                    continue
                if changes_only and entry.get("risk") == "read":
                    continue
                found.append(entry)
                if len(found) >= limit:
                    return found
        return found

    # -- pre-flight ------------------------------------------------------

    def ensure_writable(self) -> None:
        """Prove a line can be appended; raise AuditUnavailableError if not.

        Called before a DESTRUCTIVE tool runs. The check creates the parent
        directory and opens the file in append mode, which catches the realistic
        failures: read-only mount, full disk, bad permissions.
        """
        if not self.enabled:
            return
        now = time.monotonic()
        if now < self._probe_ok_until:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            try:
                _tighten_mode(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            self._probe_ok_until = 0.0
            raise AuditUnavailableError(f"audit trail is not writable: {self.path}: {exc}") from exc
        self._probe_ok_until = now + _PROBE_TTL_SECONDS
