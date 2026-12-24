"""Writes below one named home folder, for an account that owns only that (#178)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from filestation.synology_filestation import SynologyFileStation  # noqa: E402
from paths import admit_write, validate_delete_path, validate_write_path  # noqa: E402

ALICE = ["/homes/alice"]


@pytest.mark.parametrize("roots", [None, [], ["/homes"], ["/media"], ["/homes/bob"], ["/homes/ali"]])
def test_closed_unless_the_home_is_named(roots):
    with pytest.raises(ValueError):
        validate_write_path("/homes/alice/a.txt", roots)


def test_open_below_the_named_home():
    for tool, arguments in {
        "create_file": {"path": "/homes/alice/a.txt"},
        "upload_file": {"path": "/homes/alice/x/a.txt"},
        "create_directory": {"folder_path": "/homes/alice", "name": "docs"},
        "rename_file": {"path": "/homes/alice/a", "new_name": "b"},
        "copy_file": {"source_path": "/media/a", "destination_folder": "/homes/alice"},
        "move_file": {"source_path": "/homes/alice/x/a", "destination_path": "/homes/alice"},
    }.items():
        assert admit_write(tool, arguments, ALICE), tool


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("create_file", {"path": "/homes/alice"}),
        ("create_file", {"path": "/homes/bob/a"}),
        ("create_file", {"path": "/homes/alicex/a"}),
        ("create_file", {"path": "/homes/alice/../bob/a"}),
        ("create_file", {"path": "/etc/passwd"}),
        ("create_directory", {"folder_path": "/homes", "name": "alice"}),
        ("create_directory", {"folder_path": "/homes", "name": "carol"}),
        ("rename_file", {"path": "/homes/alice", "new_name": "old"}),
        ("copy_file", {"source_path": "/media/alice", "destination_folder": "/homes"}),
        ("move_file", {"source_path": "/homes/alice", "destination_path": "/homes/alice/x"}),
        ("move_file", {"source_path": "/homes/alice/a", "destination_path": "/homes"}),
        ("move_file", {"source_path": "/homes/alice/a", "destination_path": "/homes/bob"}),
    ],
)
def test_everything_else_stays_closed(tool, arguments):
    with pytest.raises(ValueError):
        admit_write(tool, arguments, ALICE)


def test_a_folder_inside_a_home_opens_only_that_folder():
    roots = ["/homes/alice/sync"]
    assert validate_write_path("/homes/alice/sync/a", roots)
    with pytest.raises(ValueError):
        validate_write_path("/homes/alice/a", roots)


def test_delete_stays_refused():
    with pytest.raises(ValueError, match="protected"):
        validate_delete_path("/homes/alice/a.txt")


def test_roots_may_be_an_iterator():
    with pytest.raises(ValueError, match="outside"):
        validate_write_path("/media/private/a", iter(["/media/public"]))


def test_move_to_a_missing_home_changes_nothing(monkeypatch):
    service = SynologyFileStation("https://nas.example:5001", "sid")
    monkeypatch.setattr(service, "_is_directory", lambda path: path in {"/homes", "/media"})
    monkeypatch.setattr(service, "_path_exists", lambda path: path == "/media/x")
    monkeypatch.setattr(service, "rename_file", lambda *a: pytest.fail("source was renamed"))
    with pytest.raises(Exception, match="critical"):
        service.move_file("/media/x", "/homes/alice")
