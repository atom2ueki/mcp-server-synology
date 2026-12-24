# src/paths.py - Write-path admission policy
"""Admission policy for paths a write is about to touch.

Two independent guards live here:

* structural — reject ambiguous paths and share/volume roots, so a client that
  passes only ``/media`` cannot turn a delete into "the whole share";
* allow-list — optional ``MCP_FILESTATION_WRITE_PATHS`` confines writes to chosen
  subtrees. It is empty by default, which keeps today's behaviour.

The policy runs before any network call, and for `delete` it runs before the
trash decision: soft delete moves the target instead of unlinking it, so it must
not become a way around either guard.
"""

from __future__ import annotations

import posixpath
import re
from typing import Iterable, Sequence

_VOLUME = re.compile(r"volume\d+")

# The same prefixes FileStation.delete refuses. Soft delete moves the target
# instead of unlinking it, so it must not become a way around this list.
_PROTECTED = ("/volume1", "/homes", "/var", "/etc", "/usr", "/bin", "/sbin")
# Writes on volume-prefixed paths (/volume1/share/...) are ordinary; only the
# volume mount itself is a root, which `_refuse_root` already rejects. Delete
# keeps the stricter list for compatibility.
_PROTECTED_WRITE = ("/homes", "/var", "/etc", "/usr", "/bin", "/sbin")


class PathOutsideRootsError(ValueError):
    """A structurally valid path that the configured roots do not admit."""


def _canonical(path: str, what: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        raise ValueError(f"{what} must be absolute")
    parts = path.strip("/").split("/")
    if any(part in {".", "..", ""} for part in parts):
        raise ValueError(f"{what} must be canonical")
    return "/" + "/".join(parts)


def _refuse_root(parts: Sequence[str], what: str) -> None:
    if len(parts) < 2 or (_VOLUME.fullmatch(parts[0]) and len(parts) < 3):
        raise ValueError(f"refusing to {what} a filesystem, volume, or share root: /{'/'.join(parts)}")


def _opened_home(canonical: str, roots: Sequence[str]) -> str | None:
    """The home folder a configured root opens for this path, if any.

    ``/homes`` holds everyone's private folders, so a root has to name one of
    them. ``/homes`` alone, which an administrator account can read in full,
    opens nothing.
    """
    for root in roots:
        parts = root.strip("/").split("/")
        if parts[0] == "homes" and len(parts) >= 2:
            if canonical == root or canonical.startswith(root + "/"):
                return f"/homes/{parts[1]}"
    return None


def _refuse_protected(canonical: str, protected: Sequence[str] = _PROTECTED) -> None:
    if any(canonical == p or canonical.startswith(p + "/") for p in protected):
        raise ValueError(f"refusing to write a protected system path: {canonical}")


def validate_delete_path(path: str) -> str:
    """Reject ambiguous paths and share/volume roots; return the canonical path."""
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        raise ValueError("delete path must be absolute")
    parts = path.strip("/").split("/")
    if any(part in {".", "..", ""} for part in parts):
        raise ValueError("delete path must be canonical; root deletion is refused")
    _refuse_root(parts, "delete")
    canonical = "/" + "/".join(parts)
    if any(canonical == p or canonical.startswith(p + "/") for p in _PROTECTED):
        raise ValueError(f"refusing to delete a protected system path: {canonical}")
    return canonical


def normalize_roots(roots: Iterable[str] | None) -> tuple[str, ...]:
    """Validate and canonicalize the File Station write allow-list.

    A relative, empty, or ``..``-containing root is a configuration error, not
    something to silently drop: dropping it would widen access. ``/`` is
    rejected too — leave the setting empty to allow every share.
    """
    normalized: list[str] = []
    for raw in roots or ():
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("File Station roots must be non-empty strings")
        raw = raw.strip()
        if not raw.startswith("/") or "\x00" in raw:
            raise ValueError(f"File Station root must be absolute: {raw}")
        if any(part == ".." for part in raw.split("/")):
            raise ValueError(f"File Station root must not contain '..': {raw}")
        # Collapse repeated and trailing slashes the same way DSM reports paths.
        canonical = posixpath.normpath(raw)
        if canonical == "/":
            raise ValueError("File Station roots must not contain '/'; leave the setting empty instead")
        if canonical not in normalized:
            normalized.append(canonical)
    return tuple(normalized)


def ensure_within_roots(canonical: str, roots: Iterable[str] | None) -> str:
    """Return ``canonical`` if it is one of, or below, a configured root."""
    allowed = normalize_roots(roots)
    if not allowed:
        return canonical
    if any(canonical == root or canonical.startswith(root + "/") for root in allowed):
        return canonical
    raise PathOutsideRootsError(
        f"{canonical} is outside the configured File Station write paths ({', '.join(allowed)})"
    )


def admit_write(
    tool: str,
    arguments: dict,
    roots: Iterable[str] | None = None,
) -> dict[str, str]:
    """Validate one File Station write; return canonical argument values.

    This is the single seam the handlers cross: each tool's target shape lives
    here, so a caller never has to know whether the target is a file path, a
    folder plus a name, or both ends of a move. Raises ValueError (including
    PathOutsideRootsError) before anything reaches the NAS.
    """
    if tool in {"create_file", "upload_file"}:
        return {"path": validate_write_path(arguments["path"], roots)}

    if tool == "rename_file":
        # Validate the destination, but rename the source: DSM takes the item
        # to rename plus the new name, not the derived path.
        source = validate_write_path(arguments["path"], roots)
        target = rename_target(source, arguments["new_name"])
        validate_write_path(target, roots)
        return {"path": source}

    if tool == "move_file":
        # A move removes the source, so both ends are writes.
        return {
            "source_path": validate_write_path(arguments["source_path"], roots),
            "destination_path": validate_write_path(
                arguments["destination_path"], roots, allow_share_root=True
            ),
        }

    if tool == "copy_file":
        folder = canonical_path(arguments["destination_folder"])
        validate_write_path(copy_target(folder, arguments["source_path"]), roots)
        return {"destination_folder": folder}

    if tool == "create_directory":
        folder = canonical_path(arguments["folder_path"])
        validate_write_path(
            create_directory_target(folder, arguments["name"]), roots
        )
        return {"folder_path": folder, "name": arguments["name"]}

    raise KeyError(f"not a guarded File Station write: {tool}")


def validate_write_path(
    path: str,
    roots: Iterable[str] | None = None,
    *,
    allow_share_root: bool = False,
) -> str:
    """Admit a write target: canonical, not a share/volume root, inside ``roots``.

    ``allow_share_root`` exists for move destinations: DSM treats an existing
    directory destination as "move into this folder", so the effective target is
    ``<destination>/<source name>``. The folder itself may be a share root; the
    entry that gets written is still one level below it.
    """
    canonical = _canonical(path, "path")
    parts = canonical.strip("/").split("/")
    if not allow_share_root:
        _refuse_root(parts, "path")
    elif _VOLUME.fullmatch(parts[0]) and len(parts) < 2:
        # A share root may be a move destination, a volume mount may not.
        raise ValueError(
            f"refusing to write a filesystem, volume, or share root: {canonical}"
        )
    roots = normalize_roots(roots)  # once: an iterator would be empty the second time
    home = _opened_home(canonical, roots)
    if home is None:
        _refuse_protected(canonical, _PROTECTED_WRITE)
    elif canonical == home and not allow_share_root:
        raise ValueError(f"refusing to replace or rename a home folder: {canonical}")
    return ensure_within_roots(canonical, roots)


def canonical_path(path: str) -> str:
    """Absolute, dot-free, without collapsing the path's own meaning."""
    return _canonical(path, "path")


def split_directory_name(folder_path: str, name: str) -> tuple[str, str]:
    """The parent folder and leaf name `create_directory` sends to DSM.

    A name containing "/" is a path below ``folder_path``. DSM's CreateFolder
    takes a single leaf name, so the leading segments extend the parent and
    ``force_parent`` decides whether missing ones are created. The write guard
    and the File Station call both use this one rule, so the path that is
    checked is always the path that is created.

    Slashes at either end of the name are ignored. Whitespace around the leaf
    is trimmed, but around a parent segment it is refused: DSM folder names may
    contain it, so trimming would silently select a different folder.
    """
    if "\\" in name:
        raise ValueError(f"Invalid directory name {name!r}: use '/' to separate nested folders")
    *parents, leaf = name.strip("/").split("/")
    leaf = leaf.strip()
    if any(segment.strip() in {"", ".", ".."} for segment in [*parents, leaf]):
        raise ValueError(f"Invalid directory name {name!r}: empty, '.' or '..' path segment")
    if any(parent != parent.strip() for parent in parents):
        raise ValueError(f"Invalid directory name {name!r}: whitespace around a parent folder")
    return "/".join([folder_path.rstrip("/"), *parents]), leaf


def create_directory_target(folder_path: str, name: str) -> str:
    """The path `create_directory` will create."""
    return "/".join(split_directory_name(folder_path, name))


def copy_target(destination_folder: str, source_path: str) -> str:
    """The file `copy_file` will write: source name preserved inside the folder."""
    name = posixpath.basename(source_path.rstrip("/"))
    if name in {"", ".", ".."}:
        raise ValueError("source_path must name a file")
    return posixpath.normpath(f"{destination_folder.rstrip('/')}/{name}")


def rename_target(path: str, new_name: str) -> str:
    """The sibling path `rename_file` will produce."""
    clean_name = new_name.strip().replace("/", "").replace("\\", "")
    if clean_name in {"", ".", ".."}:
        raise ValueError("new_name must be a plain name")
    return posixpath.normpath(f"{posixpath.dirname(path.rstrip('/'))}/{clean_name}")
