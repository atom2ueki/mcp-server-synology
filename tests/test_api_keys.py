"""API keys on the HTTP transport, tested through real MCP requests."""

import json
import logging
import os
import sys
from pathlib import Path

import mcp.types as types
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import admin_cli  # noqa: E402
import mcp_server  # noqa: E402
import nas_accounts  # noqa: E402
from api_keys import KEY_PREFIX, ApiKeyMiddleware, ApiKeyStore  # noqa: E402
from nas_store import NasStore  # noqa: E402
from secure_store import StoreError  # noqa: E402

HOME, OFFICE = "http://home.lan:5000", "http://office.lan:5000"


@pytest.fixture
def config(monkeypatch, tmp_path):
    cfg = mcp_server.config

    def nas(url):
        return {"base_url": url, "username": "mcp", "password": "x", "verify_ssl": True}

    for name, value in {
        "data_dir": tmp_path / "data",
        "require_api_key": False,
        "portal_enabled": False,
        "nas_configs": {"home": nas(HOME), "office": nas(OFFICE)},
        "audit_log_path": str(tmp_path / "audit.jsonl"),
        "confirm_secret_file": str(tmp_path / "confirm"),
        "auto_login": False,
        "tool_profile": "full",
        "nas_store": NasStore(tmp_path / "data"),
    }.items():
        monkeypatch.setattr(cfg, name, value, raising=False)
    return cfg


class Harness:
    """The server's own ASGI app, with every tool handler replaced by a recorder."""

    def __init__(self, config, tmp_path):
        self.server = mcp_server.SynologyMCPServer()
        self.keys = self.server.api_keys
        self.calls = []
        self.audit_path = tmp_path / "audit.jsonl"
        self.server.sessions = {HOME: "sid-home", OFFICE: "sid-office"}
        self.server.nas_name_map = {"home": HOME, "office": OFFICE}
        for name, (tool, handler) in list(self.server._tool_registry.items()):
            if name in ("synology_status", "synology_list_nas"):
                continue
            self.server._tool_registry[name] = (tool, self.recorder(name))
        app = self.server.server.streamable_http_app(json_response=True)
        self.http = TestClient(ApiKeyMiddleware(app, self.keys), base_url="http://127.0.0.1:8765")

    def recorder(self, name):
        async def handler(arguments):
            self.calls.append((name, self.server._get_base_url(arguments)))
            return [types.TextContent(type="text", text="done")]

        return handler

    def post(self, method, params=None, *, key=None, session=None, headers=None):
        all_headers = {"Accept": "application/json, text/event-stream", **(headers or {})}
        if key:
            all_headers["Authorization"] = f"Bearer {key}"
        if session:
            all_headers["Mcp-Session-Id"] = session
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not method.startswith("notifications/"):
            body["id"] = 1
        return self.http.post("/mcp", json=body, headers=all_headers)

    def connect(self, key=None):
        response = self.post(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
            key=key,
        )
        assert response.status_code == 200, response.text
        session = response.headers["mcp-session-id"]
        self.post("notifications/initialized", key=key, session=session)
        return session

    def call(self, tool, arguments, key=None):
        session = self.connect(key)
        response = self.post(
            "tools/call", {"name": tool, "arguments": arguments}, key=key, session=session
        )
        return response.json()["result"]

    def tools(self, key=None):
        session = self.connect(key)
        result = self.post("tools/list", key=key, session=session).json()["result"]
        return {tool["name"] for tool in result["tools"]}

    def audit(self):
        return [json.loads(line) for line in self.audit_path.read_text().splitlines()]


@pytest.fixture
def harness(config, tmp_path):
    harness = Harness(config, tmp_path)
    with harness.http:
        yield harness


def text(result):
    return result["content"][0]["text"]


class TestAuthentication:
    def test_without_keys_nothing_changes(self, harness):
        assert harness.call("list_shares", {})["isError"] is False
        assert "client" not in harness.audit()[-1]

    def test_required_refuses_anonymous_and_wrong_keys(self, harness):
        key = harness.keys.create("mac")
        harness.keys.set_required(True)
        for headers in (
            {},
            {"Authorization": "Bearer "},
            {"Authorization": f"Bearer {KEY_PREFIX}wrong"},
            {"Authorization": f"Basic {key}"},
            {"Authorization": key},
            {"X-Api-Key": key},
        ):
            response = harness.post("initialize", headers=headers)
            assert response.status_code == 401, headers
            assert response.headers["www-authenticate"] == "Bearer"
        assert harness.http.get("/anything").status_code == 401
        assert harness.call("list_shares", {}, key)["isError"] is False

    def test_revoke_applies_at_once_even_mid_session(self, harness):
        key = harness.keys.create("mac")
        session = harness.connect(key)
        # Through another instance, as the command line does it.
        assert ApiKeyStore(harness.keys._store.path).revoke("MAC") is True
        response = harness.post("tools/list", key=key, session=session)
        # Not required, so anonymous would work; a revoked key must still fail.
        assert harness.keys.required is False
        assert response.status_code == 401

    def test_foreign_bearer_token_is_anonymous_until_keys_are_required(self, harness):
        harness.keys.create("mac")
        assert harness.connect("token-for-the-reverse-proxy")
        harness.keys.set_required(True)
        assert harness.post("initialize", key="token-for-the-reverse-proxy").status_code == 401

    def test_a_session_belongs_to_the_key_that_opened_it(self, harness):
        first, second = harness.keys.create("a"), harness.keys.create("b")
        session = harness.connect(first)
        assert harness.post("tools/list", key=second, session=session).status_code == 404
        assert harness.post("tools/list", session=session).status_code == 404

    def test_environment_requires_keys_even_without_a_file(self, tmp_path):
        assert ApiKeyStore(tmp_path / "none.json", always_require=True).required is True

    @pytest.mark.parametrize("damage", ["corrupt", "remove"])
    def test_damaged_key_file_closes_the_server(self, harness, damage):
        key = harness.keys.create("mac")
        harness.connect(key)
        path = harness.keys._store.path
        path.write_text("{ not json") if damage == "corrupt" else path.unlink()
        assert harness.post("initialize", key=key).status_code == 503
        assert harness.post("initialize").status_code == 503

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_key_file_opened_to_others_closes_the_server(self, harness):
        key = harness.keys.create("mac")
        harness.connect(key)
        harness.keys._store.path.chmod(0o644)
        assert harness.post("initialize", key=key).status_code == 503

    def test_request_that_skipped_the_middleware_is_refused(self, harness):
        app = harness.server.server.streamable_http_app(json_response=True)
        with TestClient(app, base_url="http://127.0.0.1:8765") as bare:
            harness.http = bare
            session = harness.connect()
            body = harness.post("tools/list", session=session).json()
        assert "error" in body


class TestProfiles:
    def test_catalog_and_calls_follow_the_key(self, harness):
        key = harness.keys.create("bot", profile="no_destructive")
        tools = harness.tools(key)
        assert "create_directory" in tools
        assert "delete" not in tools
        assert "delete" in harness.tools()
        result = harness.call("delete", {"path": "/media/x"}, key)
        assert result["isError"] is True
        assert json.loads(text(result))["error"]["code"] == "tool_not_allowed"
        assert harness.calls == []
        assert harness.audit()[-1]["outcome"] == "rejected_by_key"

    def test_read_only_key_cannot_write(self, harness):
        key = harness.keys.create("viewer", profile="read_only")
        assert "create_directory" not in harness.tools(key)
        assert harness.call("create_directory", {"folder_path": "/a", "name": "b"}, key)["isError"]
        assert harness.calls == []

    @pytest.mark.parametrize("profile", ["read_only", "no_destructive"])
    def test_limited_key_cannot_touch_shared_sessions(self, harness, profile):
        key = harness.keys.create("viewer", profile=profile)
        assert not {"synology_login", "synology_logout"} & harness.tools(key)
        assert harness.call("synology_logout", {"nas_name": "home"}, key)["isError"] is True
        assert harness.calls == []

    def test_key_cannot_exceed_the_server_profile(self, config, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "tool_profile", "read_only")
        harness = Harness(config, tmp_path)
        key = harness.keys.create("admin", profile="full")
        with harness.http:
            assert "delete" not in harness.tools(key)


class TestNasLimit:
    @pytest.fixture
    def key(self, harness):
        return harness.keys.create("office-bot", nas=["office"])

    @pytest.mark.parametrize(
        "target",
        [{}, {"nas_name": "office"}, {"base_url": OFFICE}, {"base_url": OFFICE + "/"},
         {"nas_name": "office", "base_url": HOME}],
    )
    def test_reaches_only_its_nas(self, harness, key, target):
        assert harness.call("list_shares", target, key)["isError"] is False
        assert harness.calls == [("list_shares", OFFICE)]

    @pytest.mark.parametrize(
        "target",
        [{"nas_name": "home"}, {"base_url": HOME}, {"base_url": "http://evil.example"},
         {"nas_name": "home", "base_url": OFFICE}, {"nas_name": "nope"}, {"nas_name": HOME}],
    )
    def test_refuses_every_other_target(self, harness, key, target):
        result = harness.call("list_shares", target, key)
        assert json.loads(text(result))["error"]["code"] == "nas_not_allowed"
        assert harness.calls == []

    def test_every_tool_is_covered(self, harness, key):
        """A tool without nas_name could not be limited; only these two may lack it."""
        unlimited = {
            tool.name
            for tool, _ in harness.server._tool_registry.values()
            if "nas_name" not in tool.input_schema.get("properties", {})
            and tool.name in harness.tools(key)
        }
        assert unlimited == {"synology_status", "synology_list_nas"}

    def test_cannot_log_in_or_out(self, harness, key):
        assert {"synology_login", "synology_logout"} <= harness.tools()
        assert not {"synology_login", "synology_logout"} & harness.tools(key)
        assert harness.call("synology_logout", {"nas_name": "office"}, key)["isError"] is True

    @pytest.mark.parametrize("tool", ["synology_status", "synology_list_nas"])
    def test_other_units_are_not_mentioned(self, harness, key, tool):
        assert "home" in text(harness.call(tool, {}))
        shown = text(harness.call(tool, {}, key))
        assert "office" in shown
        assert "home" not in shown

    def test_two_units_need_a_choice(self, harness):
        key = harness.keys.create("both", nas=["home", "office"])
        assert harness.call("list_shares", {}, key)["isError"] is True
        assert harness.call("list_shares", {"nas_name": "home"}, key)["isError"] is False

    def test_limit_naming_a_removed_nas_reaches_nothing(self, harness, config, key):
        del config.nas_configs["office"]
        assert harness.call("list_shares", {}, key)["isError"] is True
        assert text(harness.call("synology_list_nas", {}, key)).count("nas_name") == 0
        assert harness.calls == []

    def test_address_shared_with_another_account_is_refused(self, harness, config, key):
        config.nas_configs["office-admin"] = dict(config.nas_configs["office"])
        assert harness.call("list_shares", {"nas_name": "office"}, key)["isError"] is True
        assert harness.calls == []
        both = harness.keys.create("both", nas=["office", "office-admin"])
        assert harness.call("list_shares", {"nas_name": "office"}, both)["isError"] is False

    def test_destructive_call_goes_to_the_limited_nas(self, harness, key):
        assert harness.call("delete", {"path": "/media/x"}, key)["isError"] is False
        assert harness.calls == [("delete", OFFICE)]


def test_audit_names_the_client(harness):
    key = harness.keys.create("Claude Mac")
    harness.call("delete", {"path": "/media/x", "nas_name": "home"}, key)
    intent, done = harness.audit()[-2:]
    assert (intent["event"], intent["client"]) == ("tool_intent", "Claude Mac")
    assert (done["outcome"], done["client"]) == ("ok", "Claude Mac")
    assert key not in harness.audit_path.read_text()


class TestStore:
    def test_only_a_hash_is_stored(self, tmp_path):
        store = ApiKeyStore(tmp_path / "k.json")
        token = store.create("mac")
        assert token.startswith(KEY_PREFIX)
        assert token[len(KEY_PREFIX):] not in store._store.path.read_text()
        assert "hash" not in store.entries()[0]

    @pytest.mark.parametrize(
        "args", [{"name": " "}, {"name": "a\nb"}, {"name": "x" * 61},
                 {"name": "a", "profile": "root"}, {"name": "a", "nas": []}]
    )
    def test_bad_input(self, tmp_path, args):
        with pytest.raises(ValueError):
            ApiKeyStore(tmp_path / "k.json").create(**args)

    def test_names_are_unique_and_require_needs_a_key(self, tmp_path):
        store = ApiKeyStore(tmp_path / "k.json")
        with pytest.raises(ValueError, match="create a key first"):
            store.set_required(True)
        store.create("Mac")
        with pytest.raises(ValueError, match="already exists"):
            store.create("mac")

    @pytest.mark.parametrize(
        "change", [{"profile": "root"}, {"nas": 5}, {"hash": None, "id": None, "profile": None}]
    )
    def test_malformed_entry_is_an_error(self, tmp_path, change):
        store = ApiKeyStore(tmp_path / "k.json")
        store.create("mac")
        data = json.loads(store._store.path.read_text())
        data["keys"][0].update(change)
        store._store.path.write_text(json.dumps(data))
        with pytest.raises(StoreError, match="malformed"):
            store.find("x")


def test_key_file_removed_while_it_is_read(tmp_path, monkeypatch):
    store = ApiKeyStore(tmp_path / "api_keys.json")
    store.create("mac")
    store.set_required(True)
    assert store.required
    other = ApiKeyStore(tmp_path / "api_keys.json")
    other.create("bot")  # changes the file, so `store` reads it again
    monkeypatch.setattr(store._store, "load", lambda: {})
    with pytest.raises(StoreError, match="disappeared"):
        store.required
    monkeypatch.undo()
    assert store.required


class FakeAuth:
    result = {"success": True, "data": {"sid": "s", "did": "device-1"}}
    seen: list = []

    def __init__(self, url, verify_ssl, register=True):
        self.url = url

    def login(self, username, password, otp_code=None, device_id=None):
        self.seen.append((self.url, username, password, otp_code))
        return self.result

    def logout(self, sid):
        self.seen.append(("logout", sid))
        return {"success": False}


class TestCommandLine:
    @pytest.fixture(autouse=True)
    def use(self, config, monkeypatch):
        monkeypatch.setattr(admin_cli, "config", config)
        monkeypatch.setattr(nas_accounts, "SynologyAuth", FakeAuth)
        monkeypatch.setattr(FakeAuth, "seen", [])
        self.config = config

    def test_keys(self, capsys):
        assert admin_cli.run(["keys", "require", "on"]) == 1
        assert admin_cli.run(["keys", "add", "bot", "--profile", "read_only", "--nas", "home"]) == 0
        token = capsys.readouterr().out.strip()
        store = ApiKeyStore(self.config.data_dir / "api_keys.json")
        client = store.find(token)
        assert (client.name, client.profile, client.nas) == ("bot", "read_only", ("home",))
        assert admin_cli.run(["keys", "require", "on"]) == 0
        assert "MCP_REQUIRE_API_KEY=true" in capsys.readouterr().err
        assert admin_cli.run(["keys", "list"]) == 0
        assert token not in capsys.readouterr().out
        assert admin_cli.run(["keys", "add", "x", "--nas", "typo"]) == 1
        assert admin_cli.run(["keys", "revoke", "bot"]) == 0
        assert admin_cli.run(["keys", "revoke", "bot"]) == 1

    def add(self, monkeypatch, *extra, answers=("pw",)):
        replies = iter(answers)
        monkeypatch.setattr(admin_cli, "_read_secret", lambda prompt: next(replies))
        return admin_cli.run(
            ["nas", "add", "garage", "--url", "HTTPS://Garage.lan:5001/", "--username", "mcp", *extra]
        )

    def test_nas_add_checks_the_login_then_stores(self, monkeypatch, capsys):
        assert self.add(monkeypatch, "--otp", answers=("pw", "123456")) == 0
        assert FakeAuth.seen == [
            ("https://garage.lan:5001", "mcp", "pw", "123456"), ("logout", "s")
        ]
        assert "Could not end the test session" in capsys.readouterr().err
        stored = self.config.nas_store.nas_config("garage")
        assert (stored["password"], stored["device_id"]) == ("pw", "device-1")
        assert admin_cli.run(["nas", "list"]) == 0
        assert "pw" not in capsys.readouterr().out
        monkeypatch.setattr(self.config, "overridden_nas", {"garage"})
        assert admin_cli.run(["nas", "remove", "garage"]) == 0
        assert "settings.json also defines 'garage'" in capsys.readouterr().err

    def test_nas_add_never_sends_a_password_to_a_wrong_or_known_address(self, monkeypatch):
        for url in ("https://nas:50011x", HOME + "/"):
            assert admin_cli.run(["nas", "add", "new", "--url", url, "--username", "u"]) == 1
        assert FakeAuth.seen == []

    def test_refused_login_stores_nothing(self, monkeypatch, capsys):
        monkeypatch.setattr(FakeAuth, "result", {"success": False, "error": {"code": 403}})
        assert self.add(monkeypatch) == 1
        assert "--otp" in capsys.readouterr().err
        assert self.config.nas_store.entries() == {}


def test_startup_warns_while_open_and_stops_on_a_bad_key_file(config, tmp_path, monkeypatch, caplog):
    import asyncio

    server = mcp_server.SynologyMCPServer()

    async def stop():
        raise RuntimeError("stop here")

    monkeypatch.setattr(server, "_auto_login_if_configured", stop)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(server.run_http())
    assert "need no API key" in caplog.text
    server.api_keys._store.path.parent.mkdir(exist_ok=True)
    server.api_keys._store.path.write_text("broken")
    with pytest.raises(StoreError):
        asyncio.run(server.run_http())
