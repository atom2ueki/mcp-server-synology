# src/upload_source.py - Reading files out of the upload directory
"""Open a file below `MCP_UPLOAD_DIR` without being led out of it.

Whoever fills that directory may be less trusted than this server, which can
read the NAS credentials. Checking a path and then opening it would leave a gap
to swap in a symlink, so every component is opened relative to its parent with
symlinks refused.
"""

from __future__ import annotations

import os
import stat
from typing import BinaryIO


def open_upload_source(root: str, source: str) -> BinaryIO:
    """Open the regular file ``source``, a path relative to ``root``."""
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise OSError("upload_file is not supported on this platform")
    if not isinstance(source, str) or "\x00" in source:
        raise ValueError("source must be a path")
    parts = source.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("source must be a plain path relative to the upload directory")

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate(parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW
            # O_NONBLOCK: opening a FIFO would otherwise wait for a writer.
            flags |= os.O_NONBLOCK if index == len(parts) - 1 else os.O_DIRECTORY
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise ValueError(
                    f"cannot open {source!r} in the upload directory "
                    f"(symlinks are refused): {exc.strerror}"
                ) from exc
            os.close(fd)
            fd = child
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"source is not a regular file: {source!r}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
