"""Offline tests for `upload_file`: what it may read, and what it sends."""

import asyncio
import json
import os
import threading
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import mcp_server
from config import SynologyConfig
from filestation.synology_filestation import SynologyFileStation, _MultipartUpload
from mcp_server import SynologyMCPServer, ToolFailureError
from tool_policy import Risk, risk_for
from upload_source import open_upload_source


class FakeDsm:
    """An HTTP server that answers like File Station and keeps what it was sent."""

    def __init__(self):
        self.files = {}
        self.uploads = []
        self.upload_error = None
        self.stored_size = None
        self.redirect = False
        dsm = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload):
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit

                path = parse_qs(urlsplit(self.path).query)["path"][0]
                if path in dsm.files:
                    entry = {"path": path, "name": path.rsplit("/", 1)[1], "isdir": False,
                             "additional": {"size": dsm.files[path]}}
                else:
                    entry = {"path": path, "code": 408}
                self.reply({"success": True, "data": {"files": [entry]}})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                message = BytesParser(policy=HTTP).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body
                )
                parts = [
                    (p.get_param("name", header="content-disposition"), p.get_filename(),
                     p.get_payload(decode=True))
                    for p in message.iter_parts()
                ]
                dsm.uploads.append((self.path, dict(self.headers), parts))
                if dsm.redirect:
                    self.send_response(307)
                    self.send_header("Location", "/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if dsm.upload_error:
                    self.reply({"success": False, "error": {"code": dsm.upload_error}})
                    return
                fields = {name: value for name, _, value in parts}
                size = len(fields["file"]) if dsm.stored_size is None else dsm.stored_size
                dsm.files[f"{fields['path'].decode()}/{parts[-1][1]}"] = size
                self.reply({"success": True, "data": {}})

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def dsm():
    fake = FakeDsm()
    yield fake
    fake.http.shutdown()
    fake.http.server_close()


@pytest.fixture
def root(tmp_path):
    (tmp_path / "secret.json").write_text("password")
    directory = tmp_path / "uploads"
    (directory / "show").mkdir(parents=True)
    (directory / "show" / "a.mp4").write_bytes(b"video")
    return directory


def upload(dsm, source_path, path):
    client = SynologyFileStation(dsm.url, "SID", syno_token="TOKEN")
    with open(source_path, "rb") as source:
        return client.upload_file(source, path)


class TestSource:
    def test_opens_a_nested_file(self, root):
        with open_upload_source(str(root), "show/a.mp4") as source:
            assert source.read() == b"video"

    @pytest.mark.parametrize(
        "source", ["", "/etc/passwd", "../secret.json", "show/../../secret.json", "./a", "show/", "a\0b"]
    )
    def test_refuses_paths_that_are_not_plain(self, root, source):
        with pytest.raises(ValueError):
            open_upload_source(str(root), source)

    def test_refuses_a_symlinked_file(self, root):
        (root / "link").symlink_to(root.parent / "secret.json")
        with pytest.raises(ValueError, match="symlinks are refused"):
            open_upload_source(str(root), "link")

    def test_refuses_a_symlinked_folder(self, root):
        (root / "out").symlink_to(root.parent)
        with pytest.raises(ValueError, match="symlinks are refused"):
            open_upload_source(str(root), "out/secret.json")

    def test_refuses_a_directory_and_a_fifo_without_hanging(self, root):
        os.mkfifo(root / "pipe")
        for source in ("show", "pipe"):
            with pytest.raises(ValueError, match="not a regular file"):
                open_upload_source(str(root), source)

    def test_missing_file(self, root):
        with pytest.raises(ValueError, match="No such file"):
            open_upload_source(str(root), "nope.mp4")


class TestUpload:
    def test_sends_exact_bytes_and_a_unicode_name(self, dsm, tmp_path):
        raw = os.urandom(300_000) + b"\r\n--boundary\r\n"
        (tmp_path / "f").write_bytes(raw)

        result = upload(dsm, tmp_path / "f", "/videos/plex/冰湖重生/冰湖重生_S01E01.mp4")

        [(url, headers, parts)] = dsm.uploads
        assert parts[-1] == ("file", "冰湖重生_S01E01.mp4", raw)
        assert {n: v.decode() for n, _, v in parts[:-1]} == {
            "path": "/videos/plex/冰湖重生", "create_parents": "true",
        }
        assert "_sid=SID" in url
        assert headers["X-SYNO-TOKEN"] == "TOKEN"
        assert result["size"] == len(raw)

    def test_never_asks_dsm_to_overwrite_or_skip(self, dsm, tmp_path):
        (tmp_path / "f").write_bytes(b"x")
        upload(dsm, tmp_path / "f", "/videos/a.mp4")
        url, _, parts = dsm.uploads[0]
        assert "overwrite" not in url
        assert "overwrite" not in [name for name, _, _ in parts]

    def test_existing_destination_is_refused_before_sending(self, dsm, tmp_path):
        dsm.files["/videos/a.mp4"] = 7
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(FileExistsError):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")
        assert dsm.uploads == []
        assert dsm.files["/videos/a.mp4"] == 7

    def test_a_collision_reported_by_dsm_is_an_error(self, dsm, tmp_path):
        dsm.upload_error = 1805
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(Exception, match="1805"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")

    def test_wrong_size_on_the_nas_is_an_error(self, dsm, tmp_path):
        dsm.stored_size = 1
        (tmp_path / "f").write_bytes(b"xyz")
        with pytest.raises(IOError, match="byte count"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")

    def test_a_redirect_is_not_followed(self, dsm, tmp_path):
        dsm.redirect = True
        (tmp_path / "f").write_bytes(b"xyz")
        with pytest.raises(IOError, match="redirected"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")
        assert len(dsm.uploads) == 1

    def test_the_source_is_read_piecewise(self):
        reads = []
        source = SimpleNamespace(read=lambda n: reads.append(n) or b"x" * n)
        size = 5 * 1024**3
        body = _MultipartUpload({}, "big", source, size)
        assert len(body) > size
        body.read(16384)  # the part header
        assert len(body.read(16384)) == 16384
        assert reads == [16384]

    def test_a_source_that_shrinks_is_an_error(self):
        body = _MultipartUpload({}, "f", SimpleNamespace(read=lambda n: b""), 10)
        body.read(16384)
        with pytest.raises(IOError, match="shrank"):
            body.read(16384)


class TestServer:
    def test_listed_only_with_an_upload_directory(self, monkeypatch):
        assert "upload_file" not in SynologyMCPServer()._tool_registry
        monkeypatch.setattr(mcp_server.config, "upload_dir", "/uploads")
        tool, _ = SynologyMCPServer()._tool_registry["upload_file"]
        assert risk_for(tool.annotations, "upload_file") is Risk.ADDITIVE

    def test_relative_upload_directory_aborts_startup(self, monkeypatch):
        monkeypatch.setenv("MCP_UPLOAD_DIR", "uploads")
        with pytest.raises(ValueError, match="absolute"):
            SynologyConfig()

    def _server(self, monkeypatch, dsm, root, roots=()):
        monkeypatch.setattr(mcp_server.config, "upload_dir", str(root))
        monkeypatch.setattr(
            mcp_server.config, "file_station_write_paths_for", lambda url: tuple(roots)
        )
        server = SynologyMCPServer()
        monkeypatch.setattr(server, "_get_base_url", lambda args: dsm.url)
        monkeypatch.setattr(
            server, "_get_filestation", lambda url: SynologyFileStation(url, "SID")
        )
        return server

    def test_uploads_and_keeps_the_source(self, monkeypatch, dsm, root):
        server = self._server(monkeypatch, dsm, root, ["/videos/plex"])
        asyncio.run(
            server._handle_upload_file({"source": "show/a.mp4", "path": "/videos/plex/a.mp4"})
        )
        assert dsm.files == {"/videos/plex/a.mp4": 5}
        assert (root / "show" / "a.mp4").read_bytes() == b"video"

    def test_write_paths_apply(self, monkeypatch, dsm, root):
        server = self._server(monkeypatch, dsm, root, ["/videos/plex"])
        with pytest.raises(ToolFailureError) as caught:
            asyncio.run(
                server._handle_upload_file({"source": "show/a.mp4", "path": "/backup/a.mp4"})
            )
        assert caught.value.payload["error"]["code"] == "path_outside_roots"
        assert dsm.uploads == []
