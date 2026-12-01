"""Chunked binary reads/uploads and temporary download links. No live NAS.

The motivating case: an MCP gateway with an output budget compresses a tool
result that carries a whole 55 KB DOCX as base64, so the file arrives cut off.
Reading and writing it in 16 KiB pieces must reproduce it byte for byte.
"""

import asyncio
import base64
import hashlib
import io
import json
import re
import zipfile
from types import SimpleNamespace

import pytest

import filestation.synology_filestation as fs_module
from filestation.chunked_upload import ChunkedUploadError, ChunkedUploadStore
from filestation.synology_filestation import SynologyFileStation
from mcp_server import SynologyMCPServer, ToolFailureError

BASE_URL = "https://nas.example.com:5001"
DOCX_PATH = "/homes/alice/Files/reports/report.docx"
CHUNK = 16 * 1024


def make_docx(target_size: int = 55 * 1024) -> bytes:
    """A real, openable DOCX of about `target_size` bytes (incompressible padding)."""
    rng = hashlib.sha256(b"seed")
    padding = bytearray()
    while len(padding) < target_size:
        rng = hashlib.sha256(rng.digest())
        padding.extend(rng.digest())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Testbericht</w:t></w:r></w:p></w:body></w:document>",
        )
        zf.writestr(zipfile.ZipInfo("word/media/image1.bin"), bytes(padding), zipfile.ZIP_STORED)
    data = buf.getvalue()
    assert 50 * 1024 < len(data) < 60 * 1024
    return data


DOCX = make_docx()


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers=None):
        self._body = body
        self.status_code = status
        self.headers = {"Content-Type": "application/octet-stream", **(headers or {})}
        self.closed = False
        self.bytes_served = 0

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        for i in range(0, len(self._body), chunk_size):
            piece = self._body[i : i + chunk_size]
            self.bytes_served += len(piece)
            yield piece

    def json(self):
        return json.loads(self._body)

    def close(self):
        self.closed = True


class FakeNAS:
    """In-memory File Station: getinfo, Download (with/without Range), Upload."""

    def __init__(self, files, *, honor_range=True, mtime=1_700_000_000):
        self.files = dict(files)
        self.honor_range = honor_range
        self.mtime = mtime
        self.downloads = []  # (path, range header or None)
        self.responses = []
        self.uploads = []
        self.corrupt_uploads = False

    def info(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return {"path": path, "type": "file", "size": len(self.files[path]), "modified": self.mtime}

    def get(self, url, params=None, headers=None, **kwargs):
        assert params.get("mode") == "download"  # binary mode, never DSM's "open"
        path = params["path"]
        body = self.files[path]
        rng = (headers or {}).get("Range")
        self.downloads.append((path, rng))
        if rng and self.honor_range:
            start, end = map(int, re.match(r"bytes=(\d+)-(\d+)", rng).groups())
            response = FakeResponse(
                body[start : end + 1],
                status=206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(body)}"},
            )
        else:
            response = FakeResponse(body)
        self.responses.append(response)
        return response

    def upload(self, local_path, directory, filename, overwrite, media_type, size):
        with open(local_path, "rb") as handle:
            data = handle.read()
        target = f"{directory}/{filename}"
        if target in self.files and not overwrite:
            raise Exception("Upload failed with error: 414")
        if self.corrupt_uploads:
            data = data[:-1] + bytes([data[-1] ^ 0xFF])
        self.files[target] = data
        self.mtime += 1
        self.uploads.append((target, size))


def make_fs(monkeypatch, nas: FakeNAS) -> SynologyFileStation:
    fs = SynologyFileStation(BASE_URL, "SID", syno_token="TOKEN")
    monkeypatch.setattr(fs, "get_file_info", nas.info)
    monkeypatch.setattr(fs, "_upload_local_file", nas.upload)
    monkeypatch.setattr(fs_module.requests, "get", nas.get)
    return fs


def reassemble(read_chunk):
    """Loop read_file_chunk until eof, as a client would."""
    parts, offset, chunks = [], 0, []
    while True:
        chunk = read_chunk(offset)
        chunks.append(chunk)
        raw = base64.b64decode(chunk["content"], validate=True)
        assert hashlib.sha256(raw).hexdigest() == chunk["chunk_sha256"]
        assert chunk["offset"] == offset and chunk["length"] == len(raw)
        parts.append(raw)
        if chunk["eof"]:
            assert chunk["next_offset"] is None
            break
        offset = chunk["next_offset"]
    return b"".join(parts), chunks


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("honor_range", [True, False], ids=["range-206", "no-range-200"])
def test_55kb_docx_read_in_16kb_chunks_is_identical(monkeypatch, honor_range):
    nas = FakeNAS({DOCX_PATH: DOCX}, honor_range=honor_range)
    fs = make_fs(monkeypatch, nas)

    data, chunks = reassemble(lambda off: fs.read_file_chunk(DOCX_PATH, off, CHUNK))

    expected_sha = hashlib.sha256(DOCX).hexdigest()
    assert data == DOCX
    assert hashlib.sha256(data).hexdigest() == expected_sha
    # The whole-file sha256 comes with the last chunk only.
    assert chunks[-1]["file_sha256"] == expected_sha
    assert all("file_sha256" not in c for c in chunks[:-1])
    assert {c["total_size"] for c in chunks} == {len(DOCX)}
    assert len({c["file_version"] for c in chunks}) == 1
    assert len(chunks) == -(-len(DOCX) // CHUNK) == 4
    # Each result stays small: 16 KiB raw is < 22 000 base64 characters.
    assert max(len(c["content"]) for c in chunks) <= 4 * CHUNK // 3 + 4
    assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
    # Whole-file hash computed once, for the last chunk.
    assert sum(1 for _p, rng in nas.downloads if rng is None) == 1
    assert all(r.closed for r in nas.responses)


def test_without_range_support_the_stream_is_cut_after_the_chunk(monkeypatch):
    big = DOCX * 6  # larger than one 64 KiB stream block
    nas = FakeNAS({DOCX_PATH: big}, honor_range=False)
    fs = make_fs(monkeypatch, nas)

    chunk = fs.read_file_chunk(DOCX_PATH, CHUNK, CHUNK, include_file_sha256=False)

    assert base64.b64decode(chunk["content"]) == big[CHUNK : 2 * CHUNK]
    assert nas.responses[-1].bytes_served <= 64 * 1024
    assert nas.responses[-1].closed


def test_short_read_is_an_error_not_a_smaller_chunk(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    original_get = nas.get

    def truncating_get(*args, **kwargs):
        response = original_get(*args, **kwargs)
        response._body = response._body[:100]
        return response

    monkeypatch.setattr(fs_module.requests, "get", truncating_get)
    with pytest.raises(IOError, match="Short read"):
        fs.read_file_chunk(DOCX_PATH, 0, CHUNK, include_file_sha256=False)


def test_wrong_content_range_is_rejected(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    original_get = nas.get

    def shifted_get(*args, **kwargs):
        response = original_get(*args, **kwargs)
        response.headers["Content-Range"] = f"bytes 1-{CHUNK}/{len(DOCX)}"
        return response

    monkeypatch.setattr(fs_module.requests, "get", shifted_get)
    with pytest.raises(IOError, match="Content-Range"):
        fs.read_file_chunk(DOCX_PATH, 0, CHUNK, include_file_sha256=False)


def test_file_change_during_read_is_an_error(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    original_get = nas.get

    def changing_get(*args, **kwargs):
        response = original_get(*args, **kwargs)
        nas.mtime += 1  # someone saves the file while we read
        return response

    monkeypatch.setattr(fs_module.requests, "get", changing_get)
    with pytest.raises(IOError, match="File changed during the read"):
        fs.read_file_chunk(DOCX_PATH, 0, CHUNK)


def test_same_second_rewrite_is_never_served_from_a_cache(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    first = fs.read_file_chunk(DOCX_PATH, 0, CHUNK, include_file_sha256=True)
    nas.files[DOCX_PATH] = DOCX[::-1]  # same size, same mtime second
    second = fs.read_file_chunk(DOCX_PATH, 0, CHUNK, include_file_sha256=True)
    assert first["file_sha256"] == hashlib.sha256(DOCX).hexdigest()
    assert second["file_sha256"] == hashlib.sha256(DOCX[::-1]).hexdigest()


def test_json_file_is_read_as_bytes(monkeypatch):
    body = b'{"report": true, "rows": [1, 2, 3]}'
    nas = FakeNAS({"/homes/alice/data.json": body})
    fs = make_fs(monkeypatch, nas)
    original_get = nas.get

    def json_typed_get(*args, **kwargs):
        response = original_get(*args, **kwargs)
        # In "open" mode DSM would label this application/json; in download mode
        # it is octet-stream, which is what the fake returns after the assert.
        return response

    monkeypatch.setattr(fs_module.requests, "get", json_typed_get)
    chunk = fs.read_file_chunk("/homes/alice/data.json")
    assert base64.b64decode(chunk["content"]) == body
    assert fs.get_file_content("/homes/alice/data.json") == body.decode()


def test_oversize_hint_beyond_chunk_limit(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    monkeypatch.setattr(SynologyFileStation, "MAX_CHUNKED_FILE_BYTES", 1000)
    with pytest.raises(ValueError, match="cannot be read in chunks"):
        fs.get_file_content(DOCX_PATH, "base64", 9000)


def test_offset_bounds(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    end = fs.read_file_chunk(DOCX_PATH, len(DOCX), CHUNK, include_file_sha256=False)
    assert end["length"] == 0 and end["eof"] and end["content"] == ""
    with pytest.raises(ValueError, match="beyond the end"):
        fs.read_file_chunk(DOCX_PATH, len(DOCX) + 1, CHUNK)
    for bad in ({"offset": -1}, {"length": 0}, {"length": 2 * 1024 * 1024}, {"offset": True}):
        args = {"offset": 0, "length": CHUNK, **bad}
        with pytest.raises(ValueError):
            fs.read_file_chunk(DOCX_PATH, args["offset"], args["length"])


def test_oversize_get_file_content_points_to_chunked_reads(monkeypatch):
    nas = FakeNAS({DOCX_PATH: DOCX})
    fs = make_fs(monkeypatch, nas)
    with pytest.raises(ValueError, match="read_file_chunk"):
        fs.get_file_content(DOCX_PATH, "base64", 9000)


# ---------------------------------------------------------------------------
# Uploading
# ---------------------------------------------------------------------------


@pytest.fixture
def server_with_nas(monkeypatch, tmp_path):
    nas = FakeNAS({})
    fs = make_fs(monkeypatch, nas)
    server = SynologyMCPServer()
    server.chunked_uploads = ChunkedUploadStore(str(tmp_path / "staging"))
    monkeypatch.setattr(server, "_get_base_url", lambda args: BASE_URL)
    monkeypatch.setattr(server, "_get_filestation", lambda url: fs)
    monkeypatch.setattr(fs, "_path_exists", lambda path: path in nas.files)
    # The DSM account is confined to its own home; name it as the write root.
    import mcp_server

    monkeypatch.setattr(
        type(mcp_server.config), "file_station_write_paths_for", lambda self, url: ("/homes/alice",)
    )
    return server, nas


def call(server, handler, arguments):
    result = asyncio.run(getattr(server, handler)(arguments))
    return json.loads(result[0].text)


def chunks_of(data: bytes, size: int = CHUNK):
    return [data[i : i + size] for i in range(0, len(data), size)]


def test_55kb_docx_upload_in_16kb_chunks_is_identical(server_with_nas):
    server, nas = server_with_nas
    sha = hashlib.sha256(DOCX).hexdigest()

    started = call(
        server,
        "_handle_chunked_upload_start",
        {"path": DOCX_PATH, "total_size": len(DOCX), "sha256": sha},
    )
    assert started["expected_chunks"] == 4
    for index, piece in enumerate(chunks_of(DOCX)):
        progress = call(
            server,
            "_handle_chunked_upload_append",
            {
                "upload_id": started["upload_id"],
                "chunk_index": index,
                "content": base64.b64encode(piece).decode(),
                "chunk_sha256": hashlib.sha256(piece).hexdigest(),
            },
        )
        assert progress["next_chunk_index"] == index + 1
    assert progress["complete"] is True
    assert nas.uploads == []  # nothing reached the NAS before finish

    done = call(
        server,
        "_handle_chunked_upload_finish",
        {"upload_id": started["upload_id"], "path": DOCX_PATH},
    )

    assert done["remote_size_verified"] and done["remote_sha256_verified"]
    assert nas.files[DOCX_PATH] == DOCX
    assert hashlib.sha256(nas.files[DOCX_PATH]).hexdigest() == sha
    assert nas.uploads == [(DOCX_PATH, len(DOCX))]

    # Read it back in chunks through the MCP handler as well.
    def read(offset):
        return call(
            server, "_handle_read_file_chunk", {"path": DOCX_PATH, "offset": offset, "length": CHUNK}
        )

    data, _ = reassemble(read)
    assert data == DOCX

    # The session is gone after a successful finish.
    with pytest.raises(ToolFailureError, match="Unknown or expired"):
        call(server, "_handle_chunked_upload_append", {"upload_id": started["upload_id"], "chunk_index": 4, "content": "AA=="})


def start_upload(server, data=DOCX, path=DOCX_PATH, sha=None, **extra):
    return call(
        server,
        "_handle_chunked_upload_start",
        {"path": path, "total_size": len(data), "sha256": sha or hashlib.sha256(data).hexdigest(), **extra},
    )["upload_id"]


def append(server, upload_id, index, piece):
    return call(
        server,
        "_handle_chunked_upload_append",
        {"upload_id": upload_id, "chunk_index": index, "content": base64.b64encode(piece).decode()},
    )


def test_out_of_order_chunk_is_refused_and_retry_is_idempotent(server_with_nas):
    server, _ = server_with_nas
    upload_id = start_upload(server)
    pieces = chunks_of(DOCX)
    append(server, upload_id, 0, pieces[0])
    with pytest.raises(ToolFailureError, match="Expected chunk_index 1, got 2"):
        append(server, upload_id, 2, pieces[2])
    retry = append(server, upload_id, 0, pieces[0])
    assert retry["duplicate"] is True and retry["received_bytes"] == len(pieces[0])
    with pytest.raises(ToolFailureError, match="Expected chunk_index 1, got 0"):
        append(server, upload_id, 0, pieces[1])  # same index, different bytes


def test_finish_refuses_incomplete_upload(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server)
    append(server, upload_id, 0, chunks_of(DOCX)[0])
    with pytest.raises(ToolFailureError, match="Upload incomplete"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})
    assert nas.files == {}


def test_finish_refuses_wrong_sha_and_discards(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server, sha="0" * 64)
    for index, piece in enumerate(chunks_of(DOCX)):
        append(server, upload_id, index, piece)
    with pytest.raises(ToolFailureError, match="sha256 mismatch"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})
    assert nas.files == {}
    with pytest.raises(ToolFailureError, match="Unknown or expired"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})


def test_too_many_bytes_are_refused(server_with_nas):
    server, _ = server_with_nas
    upload_id = start_upload(server, data=b"x" * 10)
    with pytest.raises(ToolFailureError, match="more than total_size"):
        append(server, upload_id, 0, b"y" * 11)


def test_finish_path_must_match_start(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hello")
    with pytest.raises(ToolFailureError, match="belongs to"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": "/homes/alice/other.docx"})
    assert nas.files == {}


def test_upload_outside_write_root_is_refused(server_with_nas):
    server, _ = server_with_nas
    with pytest.raises(ToolFailureError, match="protected"):
        start_upload(server, data=b"x", path="/homes/other/a.bin")


def test_remote_corruption_is_detected(server_with_nas):
    server, nas = server_with_nas
    nas.corrupt_uploads = True
    upload_id = start_upload(server)
    for index, piece in enumerate(chunks_of(DOCX)):
        append(server, upload_id, index, piece)
    with pytest.raises(ToolFailureError, match="differs from the uploaded data"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})


def test_existing_destination_needs_overwrite(server_with_nas):
    server, nas = server_with_nas
    nas.files[DOCX_PATH] = b"old"
    with pytest.raises(ToolFailureError, match="already exists"):
        start_upload(server)
    upload_id = start_upload(server, overwrite=True)
    for index, piece in enumerate(chunks_of(DOCX)):
        append(server, upload_id, index, piece)
    # overwrite must be repeated at finish, so the confirmation shows it.
    with pytest.raises(ToolFailureError, match="differs from the value given at start"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})
    call(
        server,
        "_handle_chunked_upload_finish",
        {"upload_id": upload_id, "path": DOCX_PATH, "overwrite": True},
    )
    assert nas.files[DOCX_PATH] == DOCX


def test_finish_risk_is_additive_unless_overwrite():
    from tool_policy import Risk, risk_for
    from tools import ALL_TOOLS

    spec = next(s for s in ALL_TOOLS if s.name == "chunked_upload_finish")
    assert risk_for(spec.annotations, spec.name, {"upload_id": "x", "path": "/a"}) is Risk.ADDITIVE
    assert risk_for(spec.annotations, spec.name, {"overwrite": True}) is Risk.DESTRUCTIVE


def test_retried_finish_is_idempotent(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server)
    for index, piece in enumerate(chunks_of(DOCX)):
        append(server, upload_id, index, piece)
    args = {"upload_id": upload_id, "path": DOCX_PATH}
    first = call(server, "_handle_chunked_upload_finish", args)
    again = call(server, "_handle_chunked_upload_finish", args)
    assert again["already_finished"] is True
    assert again["sha256"] == first["sha256"]
    assert len(nas.uploads) == 1


def test_abort_discards_staging(server_with_nas):
    server, _ = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hel")
    staging = server.chunked_uploads.get(upload_id).staging_path
    assert call(server, "_handle_chunked_upload_abort", {"upload_id": upload_id})["aborted"]
    import os

    assert not os.path.exists(staging)


def test_concurrent_finish_is_refused_not_repeated(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hello")
    session = server.chunked_uploads.get(upload_id)
    server.chunked_uploads.begin_finish(session)  # first finish still running
    with pytest.raises(ToolFailureError, match="already running"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})
    with pytest.raises(ToolFailureError, match="no more chunks"):
        append(server, upload_id, 1, b"x")
    server.chunked_uploads.end_finish(session)
    assert nas.uploads == []


def test_append_after_abort_does_not_recreate_staging(tmp_path):
    import os

    store = ChunkedUploadStore(str(tmp_path))
    upload_id = store.start(BASE_URL, "/x/a", 3, hashlib.sha256(b"abc").hexdigest())["upload_id"]
    session = store.get(upload_id)
    os.unlink(session.staging_path)  # abort raced in between
    with pytest.raises(ChunkedUploadError):
        store.append(upload_id, 0, "YWJj")
    assert not os.path.exists(session.staging_path)


def test_idle_uploads_expire(tmp_path):
    now = [0.0]
    store = ChunkedUploadStore(str(tmp_path), ttl_seconds=10, clock=lambda: now[0])
    upload_id = store.start(BASE_URL, "/x/a.bin", 1, hashlib.sha256(b"a").hexdigest())["upload_id"]
    now[0] = 11
    with pytest.raises(ChunkedUploadError, match="expired"):
        store.append(upload_id, 0, "YQ==")


def test_store_limits(tmp_path):
    store = ChunkedUploadStore(str(tmp_path), max_sessions=1, max_file_bytes=100)
    sha = hashlib.sha256(b"").hexdigest()
    with pytest.raises(ChunkedUploadError, match="limit"):
        store.start(BASE_URL, "/x/a", 101, sha)
    with pytest.raises(ChunkedUploadError, match="sha256"):
        store.start(BASE_URL, "/x/a", 1, "nothex")
    store.start(BASE_URL, "/x/a", 0, sha)
    with pytest.raises(ChunkedUploadError, match="Too many"):
        store.start(BASE_URL, "/x/b", 0, sha)


def test_invalid_base64_is_refused(tmp_path):
    store = ChunkedUploadStore(str(tmp_path))
    upload_id = store.start(BASE_URL, "/x/a", 3, hashlib.sha256(b"abc").hexdigest())["upload_id"]
    with pytest.raises(ChunkedUploadError, match="base64"):
        store.append(upload_id, 0, "not base64!")


def test_zero_byte_file_needs_no_chunks(server_with_nas):
    server, nas = server_with_nas
    upload_id = start_upload(server, data=b"", path="/homes/alice/empty.txt")
    call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": "/homes/alice/empty.txt"})
    assert nas.files["/homes/alice/empty.txt"] == b""


# ---------------------------------------------------------------------------
# Download links
# ---------------------------------------------------------------------------


class FakeTimer:
    instances = []

    def __init__(self, seconds, fn):
        self.seconds, self.fn, self.cancelled, self.daemon = seconds, fn, False, False
        FakeTimer.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


@pytest.fixture
def link_server(monkeypatch):
    FakeTimer.instances = []
    calls = []
    fs = SynologyFileStation(BASE_URL, "SID")
    monkeypatch.setattr(
        fs, "get_file_info", lambda path: {"path": path, "type": "file", "size": len(DOCX)}
    )

    existing = []

    def request(api, version, method, use_post=False, **params):
        calls.append((api, method, params))
        if method == "list":
            return {"links": list(existing)}
        if method == "create":
            return {"links": [{"id": "Abc123", "url": "https://nas.example.com/sharing/Abc123"}]}
        return {}

    monkeypatch.setattr(fs, "_make_request", request)
    server = SynologyMCPServer()
    monkeypatch.setattr(server, "_get_base_url", lambda args: BASE_URL)
    monkeypatch.setattr(server, "_get_filestation", lambda url: fs)
    monkeypatch.setattr("mcp_server.threading.Timer", FakeTimer)
    server.existing_links = existing
    return server, calls


def test_download_link_is_revoked_after_ttl(link_server):
    server, calls = link_server
    link = call(server, "_handle_create_download_link", {"path": DOCX_PATH})

    assert calls[0][1] == "list"
    api, method, params = calls[1]
    assert (api, method) == ("SYNO.FileStation.Sharing", "create")
    assert json.loads(params["path"]) == [DOCX_PATH]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", params["date_expired"])
    assert link["url"].startswith("https://") and link["id"] == "Abc123"
    timer = FakeTimer.instances[0]
    assert timer.seconds == 15 * 60 and timer.daemon

    timer.fn()  # TTL elapses
    assert calls[-1][1] == "delete" and calls[-1][2]["id"] == "Abc123"


def test_manual_revoke_cancels_timer(link_server):
    server, calls = link_server
    call(server, "_handle_create_download_link", {"path": DOCX_PATH, "ttl_minutes": 5})
    assert FakeTimer.instances[0].seconds == 300
    call(server, "_handle_revoke_download_link", {"link_id": "Abc123"})
    assert FakeTimer.instances[0].cancelled
    assert calls[-1][1] == "delete"


@pytest.mark.parametrize("ttl", [0, 1441, True, "15"])
def test_download_link_ttl_is_validated(link_server, ttl):
    server, calls = link_server
    with pytest.raises(ToolFailureError, match="ttl_minutes"):
        call(server, "_handle_create_download_link", {"path": DOCX_PATH, "ttl_minutes": ttl})
    assert calls == []


def test_existing_user_link_is_never_touched(link_server):
    server, calls = link_server
    server.existing_links.append({"id": "Mine", "path": DOCX_PATH})
    with pytest.raises(ToolFailureError, match="already has a sharing link"):
        call(server, "_handle_create_download_link", {"path": DOCX_PATH})
    assert [c[1] for c in calls] == ["list"]
    assert FakeTimer.instances == []


def test_revoke_refuses_links_it_did_not_create(link_server):
    server, calls = link_server
    with pytest.raises(ToolFailureError, match="Only links created"):
        call(server, "_handle_revoke_download_link", {"link_id": "SomeoneElse"})
    assert calls == []


def test_download_links_are_off_by_default(monkeypatch, link_server):
    server, calls = link_server
    import mcp_server

    monkeypatch.setattr(mcp_server.config, "download_links_enabled", False)
    with pytest.raises(ToolFailureError, match="MCP_ENABLE_DOWNLOAD_LINKS"):
        call(server, "_handle_create_download_link", {"path": DOCX_PATH})
    assert calls == []
    fresh = SynologyMCPServer()
    names = {tool.name for tool in fresh._get_tool_definitions()}
    assert "create_download_link" not in names and "revoke_download_link" not in names
    assert "read_file_chunk" in names


def test_revoke_rejects_malformed_ids(link_server):
    server, _ = link_server
    server._download_link_timers["a&b=c"] = (BASE_URL, FakeTimer(1, lambda: None))
    with pytest.raises(ToolFailureError):
        call(server, "_handle_revoke_download_link", {"link_id": "a&b=c"})


def test_tool_schemas_are_registered():
    server = SynologyMCPServer()
    tools = {tool.name: tool for tool in server._get_tool_definitions()}
    for name in (
        "read_file_chunk",
        "chunked_upload_start",
        "chunked_upload_append",
        "chunked_upload_finish",
        "chunked_upload_abort",
        "create_download_link",
        "revoke_download_link",
    ):
        assert name in tools
    assert tools["read_file_chunk"].input_schema["required"] == ["path"]
    assert SimpleNamespace(**tools["chunked_upload_start"].input_schema).required == [
        "path",
        "total_size",
        "sha256",
    ]


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_finish_schema_exposes_nas_selectors():
    server = SynologyMCPServer()
    tools = {tool.name: tool for tool in server._get_tool_definitions()}
    props = tools["chunked_upload_finish"].input_schema["properties"]
    assert "nas_name" in props and "base_url" in props
    assert tools["chunked_upload_finish"].input_schema["required"] == ["upload_id", "path"]


def test_finished_retry_is_bound_to_its_nas(server_with_nas, monkeypatch):
    server, _ = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hello")
    call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})
    monkeypatch.setattr(server, "_get_base_url", lambda args: "https://other-nas:5001")
    with pytest.raises(ToolFailureError, match="finished for"):
        call(server, "_handle_chunked_upload_finish", {"upload_id": upload_id, "path": DOCX_PATH})


def test_abort_is_refused_while_finish_runs(server_with_nas):
    server, _ = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hello")
    session = server.chunked_uploads.get(upload_id)
    server.chunked_uploads.begin_finish(session)
    with pytest.raises(ToolFailureError, match="cannot be aborted"):
        call(server, "_handle_chunked_upload_abort", {"upload_id": upload_id})
    server.chunked_uploads.end_finish(session)


def test_retry_after_failed_verification_only_verifies(server_with_nas, monkeypatch):
    server, nas = server_with_nas
    upload_id = start_upload(server)
    for index, piece in enumerate(chunks_of(DOCX)):
        append(server, upload_id, index, piece)
    fs = server._get_filestation(BASE_URL)
    real_verify = fs.verify_remote_file
    calls = {"n": 0}

    def flaky_verify(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise IOError("verification download timed out")
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(fs, "verify_remote_file", flaky_verify)
    args = {"upload_id": upload_id, "path": DOCX_PATH}
    with pytest.raises(ToolFailureError, match="retry finish to verify again"):
        call(server, "_handle_chunked_upload_finish", args)
    done = call(server, "_handle_chunked_upload_finish", args)
    assert done["remote_sha256_verified"] is True
    assert len(nas.uploads) == 1  # never uploaded twice, no destination_exists


def test_cancelled_request_keeps_the_finish_guard(server_with_nas, monkeypatch):
    server, nas = server_with_nas
    upload_id = start_upload(server, data=b"hello")
    append(server, upload_id, 0, b"hello")
    fs = server._get_filestation(BASE_URL)
    import threading as _threading

    gate = _threading.Event()
    real_upload = fs.upload_file_only

    def slow_upload(*args, **kwargs):
        gate.wait(2)
        return real_upload(*args, **kwargs)

    monkeypatch.setattr(fs, "upload_file_only", slow_upload)
    args = {"upload_id": upload_id, "path": DOCX_PATH}

    async def scenario():
        first = asyncio.create_task(server._handle_chunked_upload_finish(args))
        await asyncio.sleep(0.05)
        first.cancel()  # e.g. the gateway gave up
        await asyncio.sleep(0.05)
        with pytest.raises(ToolFailureError, match="already running"):
            await server._handle_chunked_upload_finish(args)
        gate.set()
        for _ in range(100):
            if server.chunked_uploads.finished_result(upload_id):
                break
            await asyncio.sleep(0.02)
        return await server._handle_chunked_upload_finish(args)

    result = json.loads(asyncio.run(scenario())[0].text)
    assert result["already_finished"] is True
    assert len(nas.uploads) == 1


def test_failed_chunk_write_is_rolled_back(tmp_path, monkeypatch):
    import builtins
    import os

    store = ChunkedUploadStore(str(tmp_path))
    data = b"abcdef"
    upload_id = store.start(BASE_URL, "/x/a", 6, hashlib.sha256(data).hexdigest())["upload_id"]
    store.append(upload_id, 0, base64.b64encode(b"abc").decode())
    session = store.get(upload_id)
    real_fdopen = os.fdopen

    class Failing:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()
            return False

        def write(self, raw):
            self.handle.write(raw[:1])
            self.handle.flush()
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda fd, mode: Failing(real_fdopen(fd, mode)))
    with pytest.raises(ChunkedUploadError, match="retry the same chunk"):
        store.append(upload_id, 1, base64.b64encode(b"def").decode())
    assert os.path.getsize(session.staging_path) == 3
    monkeypatch.setattr(os, "fdopen", real_fdopen)
    store.append(upload_id, 1, base64.b64encode(b"def").decode())
    store.verify_complete(session)
    assert builtins.open(session.staging_path, "rb").read() == data


def test_store_close_removes_staging(tmp_path):
    import os

    staging = tmp_path / "staging"
    store = ChunkedUploadStore(str(staging))
    upload_id = store.start(BASE_URL, "/x/a", 3, hashlib.sha256(b"abc").hexdigest())["upload_id"]
    store.append(upload_id, 0, "YWI=")
    store.close()
    assert not os.path.exists(staging)


def test_failed_auto_revoke_retries_and_stays_tracked(link_server, monkeypatch):
    server, calls = link_server
    call(server, "_handle_create_download_link", {"path": DOCX_PATH})
    fs = server._get_filestation(BASE_URL)
    monkeypatch.setattr(fs, "delete_sharing_link", lambda link_id: (_ for _ in ()).throw(IOError("DSM down")))
    FakeTimer.instances[-1].fn()  # TTL reached, DSM unreachable
    assert "Abc123" in server._download_link_timers
    assert FakeTimer.instances[-1].seconds == server.DOWNLOAD_LINK_RETRY_DELAYS[0]


def test_failed_manual_revoke_keeps_tracking(link_server, monkeypatch):
    server, _ = link_server
    call(server, "_handle_create_download_link", {"path": DOCX_PATH})
    timer = FakeTimer.instances[-1]
    fs = server._get_filestation(BASE_URL)
    monkeypatch.setattr(fs, "delete_sharing_link", lambda link_id: (_ for _ in ()).throw(IOError("timeout")))
    with pytest.raises(ToolFailureError, match="still tracked"):
        call(server, "_handle_revoke_download_link", {"link_id": "Abc123"})
    assert "Abc123" in server._download_link_timers and not timer.cancelled
