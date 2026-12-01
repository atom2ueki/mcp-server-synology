"""Chunked uploads: assemble a file from base64 pieces, then upload it once.

FileStation's Upload API has no append mode, so a file larger than what fits
into one tool call cannot be written piece by piece on the NAS itself. Instead
the server keeps a private staging file per upload, appends each decoded chunk
in order, and only when the declared byte count and sha256 match does the
finished file go to the NAS in a single upload (see
SynologyFileStation.upload_verified_file).

Chunks must arrive in order (``chunk_index`` 0, 1, 2, ...). Re-sending the last
accepted chunk with identical bytes is accepted as a no-op, so a caller can
safely retry after a lost response. Anything else out of order is refused.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ChunkedUploadError(ValueError):
    """A chunk or upload session is invalid; the message says what to do."""


@dataclass
class UploadSession:
    upload_id: str
    base_url: str
    path: str
    total_size: int
    sha256: str
    overwrite: bool
    staging_path: str
    created_at: float
    last_activity: float
    next_index: int = 0
    finishing: bool = False
    # DSM accepted the upload; a retried finish only verifies, never re-uploads.
    uploaded: bool = False
    received: int = 0
    last_chunk_sha256: Optional[str] = None
    hasher: Any = field(default_factory=hashlib.sha256)
    lock: threading.Lock = field(default_factory=threading.Lock)


class ChunkedUploadStore:
    """In-process registry of chunked uploads with TTL and size limits."""

    DEFAULT_CHUNK_BYTES = 16 * 1024
    MAX_CHUNK_BYTES = 1024 * 1024
    MAX_FILE_BYTES = 64 * 1024 * 1024
    MAX_SESSIONS = 8
    TTL_SECONDS = 60 * 60

    def __init__(
        self,
        staging_dir: Optional[str] = None,
        *,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_chunk_bytes: int = MAX_CHUNK_BYTES,
        max_sessions: int = MAX_SESSIONS,
        ttl_seconds: float = TTL_SECONDS,
        clock=time.monotonic,
    ):
        self._dir = staging_dir or tempfile.mkdtemp(prefix="synology-mcp-uploads-")
        os.makedirs(self._dir, mode=0o700, exist_ok=True)
        self.max_file_bytes = max_file_bytes
        self.max_chunk_bytes = max_chunk_bytes
        self.max_sessions = max_sessions
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._sessions: Dict[str, UploadSession] = {}
        # upload_id -> (finished_at, result), so a retried finish is idempotent.
        self._finished: Dict[str, tuple] = {}  # upload_id -> (time, base_url, result)
        self._lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def _expire_locked(self) -> None:
        now = self._clock()
        for upload_id, (finished_at, _base, _result) in list(self._finished.items()):
            if now - finished_at > self.ttl_seconds:
                del self._finished[upload_id]
        for upload_id, session in list(self._sessions.items()):
            if now - session.last_activity > self.ttl_seconds:
                self._drop_locked(upload_id)

    def _drop_locked(self, upload_id: str) -> None:
        session = self._sessions.pop(upload_id, None)
        if session is not None:
            try:
                os.unlink(session.staging_path)
            except FileNotFoundError:
                pass

    def start(
        self,
        base_url: str,
        path: str,
        total_size: int,
        sha256: str,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        if isinstance(total_size, bool) or not isinstance(total_size, int) or total_size < 0:
            raise ChunkedUploadError("total_size must be a non-negative integer")
        if total_size > self.max_file_bytes:
            raise ChunkedUploadError(
                f"total_size {total_size} exceeds the chunked upload limit of {self.max_file_bytes} bytes"
            )
        if not isinstance(sha256, str) or not _SHA256_RE.match(sha256.lower()):
            raise ChunkedUploadError("sha256 must be 64 hex characters (sha256 of the whole file)")

        with self._lock:
            self._expire_locked()
            if len(self._sessions) >= self.max_sessions:
                raise ChunkedUploadError(
                    f"Too many open uploads ({self.max_sessions}); finish or abort one first"
                )
            upload_id = uuid.uuid4().hex
            staging_path = os.path.join(self._dir, upload_id)
            fd = os.open(staging_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            now = self._clock()
            self._sessions[upload_id] = UploadSession(
                upload_id=upload_id,
                base_url=base_url,
                path=path,
                total_size=total_size,
                sha256=sha256.lower(),
                overwrite=bool(overwrite),
                staging_path=staging_path,
                created_at=now,
                last_activity=now,
            )
        return {
            "upload_id": upload_id,
            "path": path,
            "total_size": total_size,
            "recommended_chunk_bytes": self.DEFAULT_CHUNK_BYTES,
            "max_chunk_bytes": self.max_chunk_bytes,
            "expected_chunks": -(-total_size // self.DEFAULT_CHUNK_BYTES) if total_size else 0,
            "idle_ttl_seconds": int(self.ttl_seconds),
        }

    def get(self, upload_id: str) -> UploadSession:
        with self._lock:
            self._expire_locked()
            session = self._sessions.get(upload_id) if isinstance(upload_id, str) else None
        if session is None:
            raise ChunkedUploadError(
                "Unknown or expired upload_id; start a new upload with chunked_upload_start"
            )
        return session

    def abort(self, upload_id: str) -> Dict[str, Any]:
        session = self.get(upload_id)
        with session.lock:
            if session.finishing:
                raise ChunkedUploadError(
                    "finish is running for this upload_id and cannot be aborted; "
                    "call finish again to get its result"
                )
            with self._lock:
                self._drop_locked(upload_id)
        return {"success": True, "upload_id": upload_id, "aborted": True}

    def discard(self, upload_id: str) -> None:
        with self._lock:
            self._drop_locked(upload_id)

    def mark_finished(self, upload_id: str, base_url: str, result: Dict[str, Any]) -> None:
        """Drop the staged data and remember the result for retried finishes."""
        with self._lock:
            self._drop_locked(upload_id)
            self._finished[upload_id] = (self._clock(), base_url.rstrip("/"), dict(result))

    def finished_result(self, upload_id: str) -> Optional[tuple]:
        """(base_url, result) of a finished upload, or None."""
        with self._lock:
            self._expire_locked()
            entry = self._finished.get(upload_id) if isinstance(upload_id, str) else None
        return (entry[1], dict(entry[2])) if entry else None

    def close(self) -> None:
        """Remove every staging file and the staging directory (server shutdown)."""
        with self._lock:
            for upload_id in list(self._sessions):
                self._drop_locked(upload_id)
            self._finished.clear()
        try:
            for name in os.listdir(self._dir):
                os.unlink(os.path.join(self._dir, name))
            os.rmdir(self._dir)
        except FileNotFoundError:
            pass

    # -- chunks ------------------------------------------------------------

    def append(
        self,
        upload_id: str,
        chunk_index: int,
        content: str,
        chunk_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        session = self.get(upload_id)
        if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
            raise ChunkedUploadError("chunk_index must be a non-negative integer")
        if not isinstance(content, str) or not content:
            raise ChunkedUploadError("content must be a non-empty base64 string")
        if len(content) > 4 * ((self.max_chunk_bytes + 2) // 3):
            raise ChunkedUploadError(f"Chunk exceeds {self.max_chunk_bytes} decoded bytes")
        try:
            raw = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ChunkedUploadError("content is not valid strict base64") from exc
        if session.finishing:
            raise ChunkedUploadError("finish is running for this upload_id; no more chunks")
        if not raw or len(raw) > self.max_chunk_bytes:
            raise ChunkedUploadError(f"Chunk must decode to 1..{self.max_chunk_bytes} bytes")
        digest = hashlib.sha256(raw).hexdigest()
        if chunk_sha256 is not None and not isinstance(chunk_sha256, str):
            raise ChunkedUploadError("chunk_sha256 must be a hex string")
        if chunk_sha256 is not None and chunk_sha256.lower() != digest:
            raise ChunkedUploadError(
                f"chunk_sha256 mismatch for chunk {chunk_index}: received data hashes to {digest}"
            )

        with session.lock:
            with self._lock:
                still_open = self._sessions.get(upload_id) is session
            if not still_open:  # aborted or expired meanwhile: never recreate its file
                raise ChunkedUploadError(
                    "Unknown or expired upload_id; start a new upload with chunked_upload_start"
                )
            # Idempotent retry of the chunk that was just accepted.
            if chunk_index == session.next_index - 1 and digest == session.last_chunk_sha256:
                session.last_activity = self._clock()
                return self._progress(session, chunk_index, digest, duplicate=True)
            if chunk_index != session.next_index:
                raise ChunkedUploadError(
                    f"Expected chunk_index {session.next_index}, got {chunk_index}; "
                    "chunks must be sent in order"
                )
            if session.received + len(raw) > session.total_size:
                raise ChunkedUploadError(
                    f"Chunk {chunk_index} would bring the upload to "
                    f"{session.received + len(raw)} bytes, more than total_size {session.total_size}"
                )
            # No O_CREAT: if an abort removed the file meanwhile, fail instead
            # of recreating an orphan staging file.
            try:
                fd = os.open(session.staging_path, os.O_WRONLY | os.O_APPEND)
            except FileNotFoundError as exc:
                raise ChunkedUploadError(
                    "Unknown or expired upload_id; start a new upload with chunked_upload_start"
                ) from exc
            try:
                with os.fdopen(fd, "ab") as handle:
                    handle.write(raw)
            except OSError as exc:
                # Roll a partly written chunk back so a retry appends cleanly.
                try:
                    os.truncate(session.staging_path, session.received)
                except OSError:
                    with self._lock:
                        self._drop_locked(upload_id)
                    raise ChunkedUploadError(
                        f"Could not write chunk {chunk_index} and could not roll back ({exc}); "
                        "the upload was discarded, start again"
                    ) from exc
                raise ChunkedUploadError(
                    f"Could not write chunk {chunk_index} ({exc}); retry the same chunk"
                ) from exc
            session.hasher.update(raw)
            session.received += len(raw)
            session.next_index += 1
            session.last_chunk_sha256 = digest
            session.last_activity = self._clock()
            return self._progress(session, chunk_index, digest, duplicate=False)

    @staticmethod
    def _progress(session: UploadSession, index: int, digest: str, *, duplicate: bool) -> Dict[str, Any]:
        return {
            "upload_id": session.upload_id,
            "chunk_index": index,
            "chunk_sha256": digest,
            "duplicate": duplicate,
            "received_bytes": session.received,
            "total_size": session.total_size,
            "next_chunk_index": session.next_index,
            "complete": session.received == session.total_size,
        }

    def begin_finish(self, session: UploadSession) -> None:
        """Mark a finish as running; a concurrent finish is refused, not repeated."""
        with session.lock:
            if session.finishing:
                raise ChunkedUploadError(
                    "finish is already running for this upload_id; call finish again in a "
                    "moment to get its result"
                )
            session.finishing = True
            session.last_activity = self._clock()

    def end_finish(self, session: UploadSession) -> None:
        with session.lock:
            session.finishing = False

    def verify_complete(self, session: UploadSession) -> None:
        """Raise unless the staged bytes match the declared size and sha256."""
        with session.lock:
            actual_size = os.path.getsize(session.staging_path)
            if session.received != session.total_size or actual_size != session.total_size:
                raise ChunkedUploadError(
                    f"Upload incomplete: received {session.received} of {session.total_size} bytes "
                    f"(next chunk_index {session.next_index})"
                )
            # Re-hash from disk rather than trusting the running hash alone.
            digest = hashlib.sha256()
            with open(session.staging_path, "rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
            actual = digest.hexdigest()
            if actual != session.sha256 or session.hasher.hexdigest() != session.sha256:
                raise ChunkedUploadError(
                    f"sha256 mismatch: assembled data hashes to {actual}, declared {session.sha256}. "
                    "Abort and upload again."
                )
