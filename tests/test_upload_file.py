"""Offline tests for `upload_file`: what it may read, and what it sends."""

import asyncio
import io
import json
import os
import threading
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

import mcp_server
from config import SynologyConfig
from filestation.synology_filestation import SynologyFileStation, _MultipartUpload
from mcp_server import SynologyMCPServer, ToolFailureError
from tool_policy import Risk, risk_for
from upload_source import open_upload_source

needs_openat = pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="upload_file is not supported on this platform"
)


class FakeDsm:
    """An HTTP server that answers like File Station and keeps what it was sent."""

    def __init__(self):
        self.files = {}
        self.uploads = []
        self.upload_error = None
        self.stored_size = None
        self.redirect = False
        self.status = 200
        self.failing_gets = 0
        self.on_upload = lambda: None
        dsm = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload):
                raw = json.dumps(payload).encode()
                self.send_response(dsm.status if self.command == "POST" else 200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit

                if dsm.failing_gets and (dsm.uploads or dsm.failing_gets < 0):
                    dsm.failing_gets -= 1
                    self.send_error(500)
                    return
                path = parse_qs(urlsplit(self.path).query)["path"][0]
                if path in dsm.files:
                    entry = {"path": path, "name": path.rsplit("/", 1)[1], "isdir": False,
                             "additional": {"size": dsm.files[path]}}
                else:
                    entry = {"path": path, "code": 408}
                self.reply({"success": True, "data": {"files": [entry]}})

            def do_POST(self):
                length = int(self.headers["Content-Length"])
                body = self.rfile.read(length)
                if len(body) < length:
                    return  # like DSM, which stores nothing of an aborted request
                message = BytesParser(policy=HTTP).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body
                )
                parts = [
                    (p.get_param("name", header="content-disposition"), p.get_filename(),
                     p.get_payload(decode=True))
                    for p in message.iter_parts()
                ]
                dsm.uploads.append((self.path, dict(self.headers), parts))
                dsm.on_upload()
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

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()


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


@needs_openat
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
        # What DSM 7.3.2 answers when a file appears after our own check.
        dsm.upload_error = 414
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(FileExistsError):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")

    def test_wrong_size_on_the_nas_is_an_error(self, dsm, tmp_path):
        dsm.stored_size = 1
        (tmp_path / "f").write_bytes(b"xyz")
        with pytest.raises(IOError, match="byte count"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")

    def test_a_redirect_is_not_followed(self, dsm, tmp_path):
        dsm.redirect = True
        (tmp_path / "f").write_bytes(b"xyz")
        with pytest.raises(IOError, match="HTTP status 307"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")
        assert len(dsm.uploads) == 1

    def test_the_source_is_read_piecewise(self):
        reads = []
        source = SimpleNamespace(read=lambda n: reads.append(n) or b"x" * n)
        size = 5 * 1024**3
        body = _MultipartUpload({}, "big", source, size, lambda: None)
        assert len(body) > size
        body.read(16384)  # the part header
        assert len(body.read(16384)) == 16384
        assert reads == [16384]

    def test_a_source_that_shrinks_is_an_error(self):
        body = _MultipartUpload({}, "f", SimpleNamespace(read=lambda n: b""), 10, lambda: None)
        body.read(16384)
        with pytest.raises(ValueError, match="shrank"):
            body.read(16384)

    def test_nothing_is_checked_once_the_body_is_complete(self):
        checks = []
        body = _MultipartUpload({}, "f", io.BytesIO(b"x"), 1, lambda: checks.append(1))
        while not body.sent:
            assert body.read(16384)
        count = len(checks)
        assert body.read(16384) == b""
        assert len(checks) == count

    @pytest.mark.parametrize("same_size", [True, False])
    def test_a_source_changed_while_sending_is_not_stored(self, dsm, tmp_path, same_size):
        (tmp_path / "f").write_bytes(b"\0" * 10)
        with open(tmp_path / "f", "rb") as source:
            def read(amount):
                data = source.read(amount)
                (tmp_path / "f").write_bytes(b"y" * (10 if same_size else 20))
                os.utime(tmp_path / "f", ns=(1, 1))
                return data

            changing = SimpleNamespace(fileno=source.fileno, read=read)
            with pytest.raises(ValueError, match="changed during the upload"):
                SynologyFileStation(dsm.url, "SID").upload_file(changing, "/videos/a.mp4")
        assert dsm.files == {}

    def test_a_source_changed_while_dsm_answers_is_an_error(self, dsm, tmp_path):
        (tmp_path / "f").write_bytes(b"x")
        dsm.on_upload = lambda: (tmp_path / "f").write_bytes(b"longer")
        with pytest.raises(ValueError, match="left on the NAS"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")

    @pytest.mark.parametrize("name", ['12" mix.flac', "a\\b", "a\nb", "a\x7f"])
    def test_names_a_header_cannot_carry_are_refused_before_sending(self, dsm, tmp_path, name):
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(ValueError, match="file name"):
            upload(dsm, tmp_path / "f", f"/videos/{name}")
        assert dsm.uploads == []

    def test_any_2xx_is_a_success(self, dsm, tmp_path):
        dsm.status = 201
        (tmp_path / "f").write_bytes(b"x")
        assert upload(dsm, tmp_path / "f", "/videos/a.mp4")["success"]

    def test_a_pause_while_sending_gets_the_long_timeout(self, dsm, tmp_path, monkeypatch):
        seen = []
        real = requests.post
        monkeypatch.setattr(requests, "post", lambda *a, **k: seen.append(k["timeout"]) or real(*a, **k))
        (tmp_path / "f").write_bytes(b"x")
        upload(dsm, tmp_path / "f", "/videos/a.mp4")
        assert seen == [(600, 600)]

    def test_verification_is_retried(self, dsm, tmp_path, monkeypatch):
        monkeypatch.setattr(SynologyFileStation, "UPLOAD_VERIFY_DELAYS", (0, 0))
        dsm.failing_gets = 2
        (tmp_path / "f").write_bytes(b"x")
        assert upload(dsm, tmp_path / "f", "/videos/a.mp4")["success"]

    def test_failed_verification_says_so_without_the_session_id(self, dsm, tmp_path, monkeypatch):
        monkeypatch.setattr(SynologyFileStation, "UPLOAD_VERIFY_DELAYS", (0,))
        dsm.failing_gets = 9
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(IOError, match="accepted the upload.*check it before") as caught:
            upload(dsm, tmp_path / "f", "/videos/a.mp4")
        assert "_sid=***" in str(caught.value)

    def test_verification_is_not_retried_for_a_cancelled_call(self, dsm, tmp_path):
        dsm.failing_gets = 9
        (tmp_path / "f").write_bytes(b"x")
        with open(tmp_path / "f", "rb") as source, pytest.raises(IOError, match="accepted"):
            SynologyFileStation(dsm.url, "SID").upload_file(
                source, "/videos/a.mp4", lambda: bool(dsm.uploads)
            )
        assert dsm.failing_gets == 8

    def test_no_answer_after_sending_warns_the_file_may_exist(self, dsm, tmp_path, monkeypatch):
        monkeypatch.setattr(SynologyFileStation, "UPLOAD_TIMEOUT", 0.3)
        release = threading.Event()
        dsm.on_upload = lambda: release.wait(5)
        (tmp_path / "f").write_bytes(b"x")
        with pytest.raises(IOError, match="ReadTimeout; .* may be on the NAS"):
            upload(dsm, tmp_path / "f", "/videos/a.mp4")
        release.set()

    @pytest.mark.parametrize("failing_get", [False, True])
    def test_the_first_check_does_not_leak_the_session_id(self, dsm, tmp_path, failing_get):
        dsm.failing_gets = -1
        url = dsm.url if failing_get else "http://127.0.0.1:1"
        (tmp_path / "f").write_bytes(b"x")
        with open(tmp_path / "f", "rb") as source, pytest.raises(
            requests.HTTPError if failing_get else requests.ConnectionError
        ) as caught:
            SynologyFileStation(url, "SECRET-SID").upload_file(source, "/videos/a.mp4")
        assert "SECRET-SID" not in str(caught.value)
        assert "_sid=***" in str(caught.value)

    def test_the_upload_itself_does_not_leak_the_session_id(self, monkeypatch, tmp_path):
        (tmp_path / "f").write_bytes(b"x")
        monkeypatch.setattr(SynologyFileStation, "_path_exists", lambda self, path: False)
        client = SynologyFileStation("http://127.0.0.1:1", "SECRET-SID")
        with open(tmp_path / "f", "rb") as source, pytest.raises(IOError) as caught:
            client.upload_file(source, "/videos/a.mp4")
        assert "SECRET-SID" not in str(caught.value)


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

    @needs_openat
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

    @needs_openat
    def test_a_cancelled_upload_stops_and_is_audited(self, monkeypatch, dsm, root):
        """Until its thread has stopped, a retry to the same path is refused."""
        monkeypatch.setattr(mcp_server.config, "upload_dir", str(root))
        started, release = threading.Event(), threading.Event()
        seen = []

        def slow_upload(source, path, cancelled):
            started.set()
            release.wait(5)
            seen.append(cancelled())
            return {}

        server = self._server(monkeypatch, dsm, root)
        monkeypatch.setattr(
            server, "_get_filestation", lambda url: SimpleNamespace(
                upload_file=slow_upload, _format_path=SynologyFileStation(url, "SID")._format_path
            ),
        )
        outcomes = []
        monkeypatch.setattr(
            server, "_record_audit", lambda name, args, outcome, *a, **k: outcomes.append(outcome)
        )
        call = {"source": "show/a.mp4", "path": "/videos/caf\u00e9.mp4"}
        retry = {**call, "path": "/videos/cafe\u0301.mp4"}  # the same name, spelled differently

        async def scenario():
            task = asyncio.create_task(server._dispatch_tool("upload_file", call))
            await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(ValueError, match="already running"):
                await server._dispatch_tool("upload_file", retry)
            release.set()
            while server._uploads:
                await asyncio.sleep(0.01)

        asyncio.run(asyncio.wait_for(scenario(), 10))
        assert seen == [True]
        assert outcomes == ["cancelled", "error"]

    def test_a_cancelled_client_sends_nothing(self, dsm, tmp_path):
        (tmp_path / "f").write_bytes(b"x")
        with open(tmp_path / "f", "rb") as source, pytest.raises(ValueError, match="cancelled"):
            SynologyFileStation(dsm.url, "SID").upload_file(source, "/videos/a.mp4", lambda: True)
        assert dsm.files == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_xiaozhi_uploads_run_beside_other_messages_until_disconnect(monkeypatch, disconnect):
    import multiclient_bridge as mod

    bridge = mod.MCPBridge("wss://endpoint.test/mcp/", "tok")
    sent, release, stopped = [], asyncio.Event(), []

    async def handle(message, client_type):
        if "upload_file" in message:
            try:
                await release.wait()
            except asyncio.CancelledError:
                stopped.append(True)
                raise
        return message

    upload_call = json.dumps({"method": "tools/call", "params": {"name": "upload_file"}})
    ping = json.dumps({"method": "ping"})

    class Connection:
        def __init__(self):
            self.messages = iter([upload_call, ping])

        async def ping(self):
            return asyncio.sleep(0)

        def __aiter__(self):
            return self

        async def __anext__(self):
            for message in self.messages:
                return message
            if disconnect:
                await asyncio.sleep(0.01)  # the upload is under way
            else:
                release.set()
                await asyncio.gather(*bridge._upload_tasks)
            bridge.shutdown_event.set()
            raise StopAsyncIteration

        async def send(self, response):
            sent.append(response)

        async def close(self, code=None, reason=None):
            pass

    async def connect(url, **kwargs):
        return Connection()

    monkeypatch.setattr(bridge, "_handle_message", handle)
    monkeypatch.setattr(mod.websockets, "connect", connect)
    await asyncio.wait_for(bridge._xiaozhi_client(), timeout=5)
    assert sent == ([ping] if disconnect else [ping, upload_call])
    assert stopped == ([True] if disconnect else [])


@pytest.mark.parametrize("message", ["[" * 200_000, "not json", "[]", '{"method": "tools/call"}'])
def test_odd_xiaozhi_messages_are_not_uploads_and_do_not_raise(message):
    from multiclient_bridge import MCPBridge

    assert MCPBridge._is_upload(message) is False
