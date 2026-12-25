"""The web portal, through its own ASGI app in front of the MCP app."""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import mcp.types as types
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import admin_cli  # noqa: E402
import mcp_server  # noqa: E402
import nas_accounts  # noqa: E402
import portal.accounts as accounts  # noqa: E402
from api_keys import ApiKeyMiddleware, ApiKeyStore  # noqa: E402
from nas_store import NasStore  # noqa: E402
from portal import COOKIE, Portal  # noqa: E402
from secure_store import StoreError  # noqa: E402

BASE = "http://127.0.0.1:8765"
PASSWORD = "correct horse"
HOME = {
    "name": "home", "url": "http://home.lan:5000", "username": "mcp",
    "password": "secret-pw", "verify_ssl": True,
}  # fmt: skip


class FakeDsm:
    """Stands in for SynologyAuth, for the check and for the live session."""

    otp = False
    logins: list = []
    logouts: list = []

    def __init__(self, url, verify_ssl=True, register=True):
        self.url = url

    def login(self, username, password, otp_code=None, device_id=None):
        self.logins.append((self.url, username, password, otp_code, device_id))
        code = None
        if password != "secret-pw":
            code = 400
        elif self.otp and device_id != "device-1" and otp_code != "123456":
            code = 404 if otp_code else 403
        if code:
            return {"success": False, "error": {"code": code}}
        return {"success": True, "data": {"sid": f"sid-{self.url}", "did": "device-1"}}

    def logout(self, sid):
        self.logouts.append(sid)
        return {"success": True}

    def forget(self):
        pass


class Site:
    def __init__(self, cfg):
        self.config = cfg
        self.server = mcp_server.SynologyMCPServer()
        self.reached_mcp = []

        async def mcp_app(scope, receive, send):
            self.reached_mcp.append(scope["path"])
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        self.portal = Portal(
            self.server,
            ApiKeyMiddleware(mcp_app, self.server.api_keys),
            allowed_hosts=["127.0.0.1:8765"],
        )
        self.http = TestClient(self.portal, base_url=BASE)

    def call(self, method, path, body=None, **kwargs):
        if method == "GET":
            return self.http.get(f"/portal/api/{path}", **kwargs)
        return self.http.request(method, f"/portal/api/{path}", json=body or {}, **kwargs)

    def ok(self, method, path, body=None):
        response = self.call(method, path, body)
        assert response.status_code == 200, response.text
        return response.json()

    def register(self):
        code = self.portal.account.setup_code()
        self.ok("POST", "setup", {"code": code, "username": "tony", "password": PASSWORD})
        return self


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    cfg = mcp_server.config
    for name, value in {
        "data_dir": tmp_path / "data",
        "require_api_key": False,
        "portal_enabled": True,
        "http_path": "/mcp",
        "nas_configs": {},
        "_stored_nas": set(),
        "overridden_nas": set(),
        "synology_url": None,
        "synology_username": None,
        "synology_password": None,
        "audit_log_path": str(tmp_path / "audit.jsonl"),
        "confirm_secret_file": str(tmp_path / "confirm"),
        "auto_login": True,
        "tool_profile": "full",
        "nas_store": NasStore(tmp_path / "data"),
    }.items():
        monkeypatch.setattr(cfg, name, value, raising=False)
    # The real cost is tested once; every other test would only wait for it.
    monkeypatch.setattr(accounts, "_scrypt", lambda pw, salt: salt + pw.encode())
    monkeypatch.setattr(nas_accounts, "SynologyAuth", FakeDsm)
    monkeypatch.setattr(mcp_server, "SynologyAuth", FakeDsm)
    for name, fake_value in {"otp": False, "logins": [], "logouts": []}.items():
        monkeypatch.setattr(FakeDsm, name, fake_value)
    return cfg


@pytest.fixture
def new_site(cfg):
    return Site(cfg)


@pytest.fixture
def site(new_site):
    return new_site.register()


class TestSetup:
    def test_needs_the_code_which_is_not_in_the_log(self, cfg, monkeypatch, caplog, capsys):
        site = Site(cfg)
        assert site.ok("GET", "state") == {"setup": True, "user": None}
        body = {"code": "", "username": "tony", "password": PASSWORD}
        assert site.call("POST", "setup", body).status_code == 403
        monkeypatch.setattr(admin_cli, "config", cfg)
        assert admin_cli.run(["portal", "setup-code"]) == 0
        code = capsys.readouterr().out.strip()
        assert code not in caplog.text and "portal setup-code" in caplog.text
        site.ok("POST", "setup", {**body, "code": code})
        assert site.ok("GET", "state") == {"setup": False, "user": "tony"}
        assert admin_cli.run(["portal", "setup-code"]) == 1

    def test_closes_after_the_first_account(self, new_site):
        code = new_site.portal.account.setup_code()
        new_site.register()
        body = {"code": code, "username": "eve", "password": PASSWORD}
        assert new_site.call("POST", "setup", body).status_code == 403
        assert new_site.portal.account.username == "tony"

    def test_a_broken_portal_file_leaves_mcp_running(self, cfg):
        cfg.data_dir.mkdir(mode=0o700)
        (cfg.data_dir / "portal.json").write_text("{")
        (cfg.data_dir / "portal.json").chmod(0o600)
        site = Site(cfg)
        assert site.http.get("/mcp").status_code == 204
        assert site.call("GET", "state").status_code == 500

    def test_short_password_and_no_account_yet(self, new_site):
        code = new_site.portal.account.setup_code()
        body = {"code": code, "username": "tony", "password": "short"}
        assert new_site.call("POST", "setup", body).status_code == 400
        body = {"username": "", "password": ""}
        assert new_site.call("POST", "login", body).status_code == 403

    def test_reset_signs_out_and_allows_setup(self, site, cfg, monkeypatch):
        monkeypatch.setattr(admin_cli, "config", cfg)
        assert admin_cli.run(["portal", "reset"]) == 0
        assert site.call("GET", "overview").status_code == 401
        assert site.ok("GET", "state")["setup"] is True


class TestSignIn:
    def test_everything_needs_a_session(self, site):
        site.http.cookies.clear()
        routes = [r for r in site.portal.app.routes if r.path.startswith("/portal/api/")]
        open_routes = {"state", "setup", "login", "logout"}
        checked = 0
        for route in routes:
            if route.path.rsplit("/", 1)[1] in open_routes:
                continue
            for method in route.methods - {"HEAD"}:
                path = route.path.replace("{name}", "home").removeprefix("/portal/api/")
                assert site.call(method, path).status_code == 401, route.path
                checked += 1
        assert checked >= 10

    def test_an_api_key_is_no_session(self, site):
        site.http.cookies.clear()
        key = site.server.api_keys.create("bot")
        headers = {"Authorization": f"Bearer {key}"}
        assert site.call("GET", "overview", headers=headers).status_code == 401
        site.http.cookies.set(COOKIE, key)
        assert site.call("GET", "overview").status_code == 401

    def test_cookie_flags(self, site):
        body = {"username": "tony", "password": PASSWORD}
        cookie = site.call("POST", "login", body).headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "path=/portal" in cookie
        assert "secure" not in cookie
        headers = {"X-Forwarded-Proto": "https"}
        assert (
            "secure"
            in site.call("POST", "login", body, headers=headers).headers["set-cookie"].lower()
        )

    def test_logout_ends_the_session_on_the_server(self, site):
        token = site.http.cookies[COOKIE]
        site.ok("POST", "logout")
        site.http.cookies.set(COOKIE, token)
        assert site.call("GET", "overview").status_code == 401

    def test_password_change_ends_other_sessions(self, site):
        other = TestClient(site.portal, base_url=BASE, cookies=dict(site.http.cookies))
        wrong = {"current": "nope", "new": "another password"}
        assert site.call("POST", "password", wrong).status_code == 403
        site.ok("POST", "password", {"current": PASSWORD, "new": "another password"})
        assert site.call("GET", "overview").status_code == 200
        assert other.get("/portal/api/overview").status_code == 401

    def test_sessions_expire(self, site, monkeypatch):
        now = accounts.time.monotonic()
        monkeypatch.setattr(accounts.time, "monotonic", lambda: now + accounts.SESSION_SECONDS + 1)
        assert site.call("GET", "overview").status_code == 401

    def test_guessing_is_slowed_down(self, site):
        wrong = {"username": "tony", "password": "wrong"}
        codes = [site.call("POST", "login", wrong).status_code for _ in range(7)]
        assert codes == [403] * 5 + [429] * 2
        right = {"username": "tony", "password": PASSWORD}
        assert site.call("POST", "login", right).status_code == 429

    def test_parallel_guesses_do_not_slip_through(self, site):
        tried = []

        def attempt():
            tried.append(1)
            raise accounts.DeniedError("no")

        class Request:
            client = type("Client", (), {"host": "10.0.0.9"})

        async def burst():
            jobs = [site.portal._guarded(Request(), attempt) for _ in range(20)]
            return await asyncio.gather(*jobs, return_exceptions=True)

        site.portal._guessing = asyncio.Lock()
        asyncio.run(burst())
        assert len(tried) == accounts.Throttle.FREE


def test_password_is_stored_as_a_slow_salted_hash(tmp_path):
    account = accounts.PortalAccount(tmp_path / "portal.json")
    account.create(account.setup_code(), "tony", PASSWORD)
    stored = (tmp_path / "portal.json").read_text()
    assert PASSWORD not in stored
    assert account.verify("tony", PASSWORD)
    assert not account.verify("tony", PASSWORD + "x")
    assert not account.verify("eve", PASSWORD)


class TestOtherSites:
    def test_foreign_origin(self, site):
        site.ok("POST", "keys", {"name": "mac", "profile": "full", "nas": None})
        body = {"required": True}
        for origin in ("https://evil.example", "null", "http://127.0.0.1:9999"):
            response = site.call("POST", "keys/require", body, headers={"Origin": origin})
            assert response.status_code == 403
        assert not site.server.api_keys.required
        assert site.call("POST", "keys/require", body, headers={"Origin": BASE}).status_code == 200

    def test_form_post(self, site):
        response = site.http.post("/portal/api/keys/require", data={"required": "true"})
        assert response.status_code == 415

    def test_foreign_host(self, site):
        for path in ("/portal", "/portal/api/state", "/portal/api/overview"):
            assert site.http.get(path, headers={"Host": "evil.example"}).status_code == 421

    def test_headers(self, site):
        for path in ("/portal", "/portal/app.js", "/portal/api/state"):
            headers = site.http.get(path).headers
            assert "default-src 'none'" in headers["content-security-policy"]
            assert "frame-ancestors 'none'" in headers["content-security-policy"]


class TestRouting:
    def test_only_portal_paths_are_taken(self, site):
        for path in ("/mcp", "/portalx", "/other"):
            assert site.http.get(path).status_code == 204
        assert site.reached_mcp == ["/mcp", "/portalx", "/other"]
        assert site.http.get("/", follow_redirects=False).headers["location"] == "/portal"

    def test_mcp_path_cannot_be_inside_the_portal(self, cfg, monkeypatch):
        monkeypatch.setattr(cfg, "http_path", "/portal/mcp")
        with pytest.raises(ValueError, match="MCP_HTTP_PATH"):
            Site(cfg)


class TestNas:
    def test_add_connects_and_hides_the_password(self, site):
        assert site.ok("POST", "nas", HOME) == {}
        overview = site.call("GET", "overview")
        assert "secret-pw" not in overview.text
        (nas,) = overview.json()["nas"]
        assert (nas["name"], nas["source"], nas["connected"]) == ("home", "stored", True)
        assert site.server._get_base_url({"nas_name": "home"}) == HOME["url"]
        assert "secret-pw" not in (site.config.data_dir / "nas.json").read_text()

    def test_refused_login_stores_nothing(self, site):
        response = site.call("POST", "nas", {**HOME, "password": "bad"})
        assert response.status_code == 400 and "wrong" in response.json()["error"]
        assert site.ok("GET", "overview")["nas"] == []

    def test_two_factor(self, site, monkeypatch):
        monkeypatch.setattr(FakeDsm, "otp", True)
        assert site.call("POST", "nas", HOME).json()["otp_required"] is True
        assert site.ok("POST", "nas", {**HOME, "otp": "123456"}) == {}
        assert site.config.nas_configs["home"]["device_id"] == "device-1"
        # The live session and a later edit use the device token, not a code.
        assert FakeDsm.logins[-1][3:] == (None, "device-1")
        site.ok("PUT", "nas/home", {**HOME, "password": "", "note": "attic"})
        assert site.config.nas_configs["home"]["device_id"] == "device-1"

    def test_duplicates(self, site):
        site.ok("POST", "nas", HOME)
        assert site.call("POST", "nas", {**HOME, "url": "http://b.lan:5000"}).status_code == 400
        assert site.call("POST", "nas", {**HOME, "name": "b"}).status_code == 400

    @pytest.mark.parametrize(
        "change", [{"url": "http://evil.lan:5000"}, {"username": "x"}, {"verify_ssl": False}]
    )
    def test_saved_password_is_not_sent_elsewhere(self, site, change):
        site.ok("POST", "nas", HOME)
        before = len(FakeDsm.logins)
        response = site.call("PUT", "nas/home", {**HOME, "password": "", **change})
        assert response.status_code == 400 and "password again" in response.json()["error"]
        assert len(FakeDsm.logins) == before

    def test_edit_moves_the_session(self, site):
        site.ok("POST", "nas", HOME)
        site.ok("PUT", "nas/home", {**HOME, "url": "http://new.lan:5000", "write_paths": ["/a"]})
        assert set(site.server.sessions) == {"http://new.lan:5000"}
        assert f"sid-{HOME['url']}" in FakeDsm.logouts
        assert site.server._get_base_url({"nas_name": "home"}) == "http://new.lan:5000"
        assert list(site.config.nas_configs["home"]["filestation_write_paths"]) == ["/a"]

    def test_remove_disconnects_at_once(self, site):
        site.ok("POST", "nas", HOME)
        site.ok("DELETE", "nas/home")
        assert site.server.sessions == {} and site.config.nas_configs == {}
        with pytest.raises(Exception):
            site.server._get_base_url({"nas_name": "home"})

    def test_saved_but_not_connected_is_said(self, site, monkeypatch):
        def fail(name):
            raise RuntimeError("down")

        monkeypatch.setattr(site.server, "connect_nas", fail)
        assert "could not connect" in site.ok("POST", "nas", HOME)["warning"]
        assert site.call("POST", "nas/home/connect").status_code == 400

    def test_settings_entry_is_read_only_until_imported(self, site):
        site.config.nas_configs["old"] = {
            "base_url": "http://old.lan:5000", "username": "mcp", "password": "secret-pw",
            "verify_ssl": True,
        }  # fmt: skip
        assert site.ok("GET", "overview")["nas"][0]["source"] == "settings.json"
        assert site.call("DELETE", "nas/old").status_code == 404
        assert site.call("PUT", "nas/old", {**HOME, "password": "x"}).status_code == 404
        site.ok("POST", "nas/import", {"name": "old", "new_name": "old"})
        assert site.ok("GET", "overview")["nas"][0]["source"] == "stored"
        # The file still has it, so removing it here has to say so.
        assert "settings.json" in site.ok("DELETE", "nas/old")["warning"]

    def test_import_from_env_keeps_limited_keys_working(self, site, monkeypatch):
        for name, value in (
            ("url", "http://env.lan:5000"),
            ("username", "mcp"),
            ("password", "secret-pw"),
        ):
            monkeypatch.setattr(site.config, f"synology_{name}", value)
        (nas,) = site.ok("GET", "overview")["nas"]
        assert (nas["name"], nas["source"]) == ("default", "env")
        site.ok("POST", "keys", {"name": "bot", "profile": "read_only", "nas": ["default"]})
        assert site.call("POST", "nas", HOME).status_code == 409
        site.ok("POST", "nas/import", {"name": "default", "new_name": "attic"})
        overview = site.ok("GET", "overview")
        assert [(n["name"], n["source"], n["connected"]) for n in overview["nas"]] == [
            ("attic", "stored", True)
        ]
        assert overview["keys"][0]["nas"] == ["attic"]
        assert set(site.server.nas_name_map) == {"attic"}

    @pytest.mark.parametrize("from_env", [True, False])
    def test_import_closes_the_session_under_the_old_spelling(self, site, monkeypatch, from_env):
        old = "http://NAS.lan:80"
        if from_env:
            for name, value in (("url", old), ("username", "mcp"), ("password", "secret-pw")):
                monkeypatch.setattr(site.config, f"synology_{name}", value)
        else:
            site.config.nas_configs["default"] = {
                "base_url": old, "username": "mcp", "password": "secret-pw", "verify_ssl": True,
            }  # fmt: skip
        site.server.connect_nas("default" if not from_env else None)
        new = "attic" if from_env else None
        if not from_env:
            # 'default' is reserved for the environment.
            site.config.nas_configs["attic"] = site.config.nas_configs.pop("default")
        site.ok("POST", "nas/import", {"name": "default" if from_env else "attic", "new_name": new})
        assert set(site.server.sessions) == {"http://nas.lan"}
        site.ok("DELETE", "nas/attic")
        assert site.server.sessions == {}

    def test_removing_names_the_keys_that_stay(self, site):
        site.ok("POST", "nas", HOME)
        site.ok("POST", "keys", {"name": "bot", "profile": "full", "nas": ["home"]})
        assert "bot" in site.ok("DELETE", "nas/home")["warning"]

    def test_device_token_is_not_sent_with_a_weaker_check(self, site, monkeypatch):
        monkeypatch.setattr(FakeDsm, "otp", True)
        site.ok("POST", "nas", {**HOME, "otp": "123456"})
        assert site.call("PUT", "nas/home", {**HOME, "verify_ssl": False}).status_code == 400
        assert FakeDsm.logins[-1][4] is None


def test_a_login_check_does_not_replace_the_live_session(monkeypatch):
    from auth import synology_auth

    live = synology_auth.SynologyAuth("http://live.lan")
    monkeypatch.setattr(synology_auth.SynologyAuth, "login", lambda *a, **k: {"success": False})
    with pytest.raises(nas_accounts.LoginRefusedError):
        nas_accounts.check_login("http://live.lan", "mcp", "x", verify_ssl=True)
    assert synology_auth.get_auth_for_url("http://live.lan") is live


@pytest.mark.parametrize("portal, offered", [(True, False), (False, True)])
def test_no_login_tool_while_the_portal_waits_for_a_nas(cfg, monkeypatch, portal, offered):
    monkeypatch.setattr(cfg, "http_enabled", True)
    monkeypatch.setattr(cfg, "portal_enabled", portal)
    assert ("synology_login" in mcp_server.SynologyMCPServer()._tool_registry) is offered


class TestReview:
    """Failures found in review."""

    OFFICE = {**HOME, "name": "office", "url": "http://office.lan:5000"}

    def env(self, site, monkeypatch, url="http://env.lan:5000"):
        for name, value in (("url", url), ("username", "mcp"), ("password", "secret-pw")):
            monkeypatch.setattr(site.config, f"synology_{name}", value)
            monkeypatch.setenv(f"SYNOLOGY_{name}".upper(), value)

    def test_waiting_call_never_gets_another_nas(self, site):
        for nas in (HOME, self.OFFICE):
            site.ok("POST", "nas", nas)
        server = site.server
        server._close_session(HOME["url"])
        result = []

        def call():
            try:
                result.append(server._get_base_url({"nas_name": "home"}))
            except Exception as exc:
                result.append(exc)

        with server._session_lock(HOME["url"]):
            waiting = threading.Thread(target=call)
            waiting.start()
            time.sleep(0.2)
            assert not result
            server.disconnect_nas("home")
        waiting.join(5)
        assert isinstance(result[0], ValueError)
        assert "home" not in server.nas_name_map

    def test_waiting_call_does_not_use_a_changed_address(self, site):
        site.ok("POST", "nas", HOME)
        server = site.server
        real = server._session_lock

        def lock_after_edit(url):
            server._session_lock = real
            site.config.nas_configs["home"] = {
                **site.config.nas_configs["home"], "base_url": "http://new.lan:5000",
            }  # fmt: skip
            return real(url)

        server._close_session(HOME["url"])
        server._session_lock = lock_after_edit
        with pytest.raises(ValueError, match="just changed"):
            server._get_base_url({"nas_name": "home"})
        assert server.sessions == {}

    def test_default_nas_and_session_survive_a_note(self, site, monkeypatch):
        for nas in (HOME, self.OFFICE):
            site.ok("POST", "nas", nas)
        site.ok("PUT", "nas/home", {**HOME, "password": "", "note": "x", "write_paths": ["/a"]})
        assert FakeDsm.logouts.count(f"sid-{HOME['url']}") == 2  # the two login checks
        assert site.server._get_base_url({}) == HOME["url"]
        assert site.config.file_station_write_paths_for(HOME["url"]) == ("/a",)
        # Down or being edited: an error, never another NAS.
        with monkeypatch.context() as patch:
            refused = {"success": False, "error": {"code": 1}}
            patch.setattr(FakeDsm, "login", lambda *a, **k: refused)
            site.server.sessions.pop(HOME["url"])
            with pytest.raises(RuntimeError, match="use home; pass nas_name .*office"):
                site.server._get_base_url({})
            assert site.server._confirmation_target("delete", {}) == HOME["url"]
        # A full reconnect puts its session last, and it is still the default.
        site.ok("PUT", "nas/home", {**HOME, "username": "other"})
        assert list(site.server.sessions)[0] == self.OFFICE["url"]
        assert site.server._get_base_url({}) == HOME["url"]

    def test_env_nas_that_was_down_at_start(self, site, monkeypatch):
        self.env(site, monkeypatch)
        assert site.server._get_base_url({}) == "http://env.lan:5000"
        site.server.sessions.clear()
        site.ok("POST", "nas/default/connect")
        assert site.ok("GET", "overview")["nas"][0]["connected"] is True

    def test_renewed_device_token_is_kept(self, site, monkeypatch):
        monkeypatch.setattr(FakeDsm, "otp", True)
        site.ok("POST", "nas", {**HOME, "otp": "123456"})
        reply = {"success": True, "data": {"sid": "s", "did": "device-2"}}
        monkeypatch.setattr(FakeDsm, "login", lambda *a, **k: reply)
        site.ok("PUT", "nas/home", {**HOME, "password": "", "note": "x"})
        assert site.config.nas_store.nas_config("home")["device_id"] == "device-2"

    def test_env_import_keeps_the_2fa_token_and_removal_warns(self, site, monkeypatch):
        self.env(site, monkeypatch)
        site.server._get_base_url({})
        site.server.auth_instances["http://env.lan:5000"].current_device_id = "device-1"
        monkeypatch.setattr(FakeDsm, "otp", True)
        assert site.ok("POST", "nas/import", {"name": "default", "new_name": "attic"}) == {}
        assert "SYNOLOGY_URL" in site.ok("DELETE", "nas/attic")["warning"]

    def test_settings_name_that_cannot_be_stored(self, site):
        site.config.nas_configs["Living Room"] = {
            "base_url": "http://a.lan", "username": "mcp", "password": "x", "verify_ssl": True,
        }  # fmt: skip
        response = site.call("POST", "nas/import", {"name": "Living Room"})
        assert response.status_code == 400 and "settings.json" in response.json()["error"]

    def test_stored_but_unused_entry_can_be_connected_or_removed(self, site):
        for nas in (HOME, self.OFFICE):
            site.ok("POST", "nas", nas)
            site.server.disconnect_nas(nas["name"])
        sources = {nas["name"]: nas["source"] for nas in site.ok("GET", "overview")["nas"]}
        assert sources == {"home": "unused", "office": "unused"}
        site.ok("POST", "nas/home/connect")
        (site.config.data_dir / "master.key").unlink()
        assert site.call("POST", "nas/office/connect").status_code in (400, 500)
        site.ok("DELETE", "nas/office")
        assert [nas["name"] for nas in site.ok("GET", "overview")["nas"]] == ["home"]

    def test_configured_origin_behind_a_proxy_that_drops_the_port(self, site, monkeypatch):
        monkeypatch.setattr(site.config, "http_allowed_origins", ["https://nas.example:8443"])
        headers = {"Origin": "https://nas.example:8443"}
        assert site.call("POST", "logout", headers=headers).status_code == 200

    def test_portal_switch(self, monkeypatch):
        import config as config_module

        for value, expected in (("", True), ("0", False), ("off", False), ("true", True)):
            monkeypatch.setenv("MCP_PORTAL", value)
            assert config_module._env_switch("MCP_PORTAL", default=True) is expected


class TestOnDemandLogin:
    def setup_env(self, site, monkeypatch, login):
        TestReview().env(site, monkeypatch)
        monkeypatch.setattr(FakeDsm, "login", login)

    def test_does_not_block_other_requests(self, site, monkeypatch):
        def slow(self, *a, **k):
            time.sleep(0.5)
            return {"success": True, "data": {"sid": "s"}}

        self.setup_env(site, monkeypatch, slow)
        server = site.server
        tool, _ = server._tool_registry["synology_system_info"]

        async def handler(arguments):
            return [types.TextContent(type="text", text=server._get_base_url(arguments))]

        server._tool_registry["synology_system_info"] = (tool, handler)

        async def run():
            call = asyncio.create_task(server._dispatch_tool("synology_system_info", {}))
            longest, before = 0.0, time.monotonic()
            while not call.done():
                await asyncio.sleep(0.01)
                longest = max(longest, time.monotonic() - before)
                before = time.monotonic()
            return longest, call.result()[0].text

        longest, url = asyncio.run(run())
        assert longest < 0.3 and url == "http://env.lan:5000"

    def test_failure_is_not_repeated_at_once(self, site, monkeypatch):
        tries = []

        def refuse(self, *a, **k):
            tries.append(1)
            return {"success": False, "error": {"code": 400}}

        self.setup_env(site, monkeypatch, refuse)
        for _ in range(3):
            with pytest.raises(Exception, match="400"):
                site.server._get_base_url({})
        assert len(tries) == 1
        assert site.call("POST", "nas/default/connect").status_code == 400
        assert len(tries) == 2  # the button always tries
        monkeypatch.setattr(site.server, "LOGIN_RETRY_SECONDS", 0)
        with pytest.raises(Exception, match="400"):
            site.server._get_base_url({})
        assert len(tries) == 3

    def test_name_and_address_together(self, site):
        """The name wins, so the login it needs must not be skipped."""
        site.ok("POST", "nas", HOME)
        tool, _ = site.server._tool_registry["delete"]
        both = {"nas_name": "home", "base_url": HOME["url"]}
        assert not site.server._needs_login(tool, both)
        site.server.sessions.clear()
        assert site.server._needs_login(tool, both)
        assert not site.server._needs_login(tool, {"base_url": HOME["url"]})

    def test_failures_of_startup_and_button_count_too(self, site, monkeypatch, caplog):
        tries = []

        def refuse(self, *a, **k):
            tries.append(1)
            return {"success": False, "error": {"code": 400}}

        self.setup_env(site, monkeypatch, refuse)
        with pytest.raises(Exception, match="Auto-login failed"):
            asyncio.run(site.server._auto_login_if_configured())
        with pytest.raises(RuntimeError, match="Next try in"):
            site.server._get_base_url({})
        assert len(tries) == 1
        assert site.call("POST", "nas/default/connect").status_code == 400
        assert len(tries) == 2

    def test_a_failed_logout_is_logged(self, site, monkeypatch, caplog):
        site.ok("POST", "nas", HOME)
        refused = {"success": False, "error": {"code": 119}}
        monkeypatch.setattr(FakeDsm, "logout", lambda self, sid: refused)
        site.ok("DELETE", "nas/home")
        assert "Could not end the DSM session" in caplog.text

    def test_approved_call_without_a_name(self, site, monkeypatch):
        self.setup_env(site, monkeypatch, FakeDsm.login)
        monkeypatch.setattr(site.config, "confirm_mode", "off")
        server = site.server
        tool, _ = server._tool_registry["delete"]

        async def handler(arguments):
            assert arguments["base_url"] in server.sessions
            return [types.TextContent(type="text", text="done")]

        server._tool_registry["delete"] = (tool, handler)
        assert asyncio.run(server._dispatch_tool("delete", {"path": "/a/b"}))[0].text == "done"


def test_edit_after_the_command_line_replaced_the_entry(site):
    site.ok("POST", "nas", HOME)
    store, new = site.config.nas_store, {**HOME, "url": "http://b.lan:5000"}
    store.remove("home")
    store.add(
        "home", url=new["url"], username="mcp", password="secret-pw", verify_ssl=True
    )  # fmt: skip
    site.ok("PUT", "nas/home", new)
    assert set(site.server.sessions) == {"http://b.lan:5000"}


def test_forgotten_auth_never_logs_in_again(monkeypatch):
    from auth import synology_auth

    auth = synology_auth.SynologyAuth("http://gone.lan")
    auth._credentials = ("mcp", "x")
    auth.forget()
    assert synology_auth.get_auth_for_url("http://gone.lan") is None
    assert auth.relogin("old") is False


def test_removal_during_a_first_login_wins(monkeypatch):
    from auth import synology_auth

    auth = synology_auth.SynologyAuth("http://gone.lan")
    ended = []

    class Answer:
        status_code = 200

        def raise_for_status(self):
            auth.forget()  # the portal removes the NAS while DSM answers

        def json(self):
            return {"success": True, "data": {"sid": "late"}}

    monkeypatch.setattr(synology_auth.requests, "post", lambda *a, **k: Answer())
    monkeypatch.setattr(auth, "logout", lambda sid, kind=None: ended.append(sid))
    assert auth.login("mcp", "x")["success"] is False
    assert ended == ["late"] and auth._credentials is None


def test_removal_during_a_renewal_wins(monkeypatch):
    from auth import synology_auth

    auth = synology_auth.SynologyAuth("http://gone.lan")
    auth._credentials = ("mcp", "x")
    auth.on_relogin = lambda *a: pytest.fail("the removed session came back")
    ended = []

    def login(*args, **kwargs):
        auth.forget()  # the portal removes the NAS while DSM answers
        auth._credentials = ("mcp", "x")
        return {"success": True, "data": {"sid": "late"}}

    monkeypatch.setattr(auth, "login_with_session", login)
    monkeypatch.setattr(auth, "logout", ended.append)
    assert auth.relogin("old") is False
    assert ended == ["late"] and auth._credentials is None


class TestKeys:
    def test_create_require_revoke(self, site):
        site.ok("POST", "nas", HOME)
        body = {"name": "mac", "profile": "read_only", "nas": ["home"]}
        token = site.ok("POST", "keys", body)["token"]
        assert token not in site.call("GET", "overview").text
        site.ok("POST", "keys/require", {"required": True})
        headers = {"Authorization": f"Bearer {token}"}
        assert site.http.post("/mcp", headers=headers).status_code == 204
        assert site.http.post("/mcp").status_code == 401
        site.ok("POST", "keys/revoke", {"name": "mac"})
        assert site.http.post("/mcp", headers=headers).status_code == 401

    def test_bad_input(self, site):
        for body in (
            {"name": "mac", "profile": "root", "nas": None},
            {"name": "mac", "profile": "full", "nas": ["nowhere"]},
            {"name": "mac", "profile": "full", "nas": "home"},
            {"name": "mac", "profile": "full", "nas": []},
            {"profile": "full"},
        ):
            assert site.call("POST", "keys", body).status_code == 400, body
        assert site.ok("GET", "overview")["keys"] == []
        assert site.call("POST", "keys/require", {"required": "yes"}).status_code == 400

    def test_changes_are_audited_without_secrets(self, site, tmp_path):
        site.ok("POST", "nas", HOME)
        token = site.ok("POST", "keys", {"name": "mac", "profile": "full", "nas": None})["token"]
        log = (tmp_path / "audit.jsonl").read_text()
        tools = [json.loads(line)["tool"] for line in log.splitlines()]
        assert tools == ["portal.setup", "portal.nas_add", "portal.key_add"]
        assert not any(secret in log for secret in ("secret-pw", PASSWORD, token))


@pytest.mark.parametrize("auto_login", [True, False])
def test_with_several_nas_a_change_must_name_one(site, monkeypatch, auto_login):
    monkeypatch.setattr(site.config, "auto_login", auto_login)
    server, reached = site.server, []
    for tool_name in ("create_directory", "list_directory"):
        tool, _ = server._tool_registry[tool_name]

        async def handler(arguments):
            reached.append(arguments)
            return [types.TextContent(type="text", text="done")]

        server._tool_registry[tool_name] = (tool, handler)

    def call(tool_name, **arguments):
        asyncio.run(server._dispatch_tool(tool_name, {"path": "/a", **arguments}))

    site.ok("POST", "nas", HOME)
    call("create_directory", folder_path="/a", name="b")  # one NAS: nothing to choose
    site.ok("POST", "nas", TestReview.OFFICE)
    with pytest.raises(mcp_server.ToolFailureError, match="home, office"):
        call("create_directory", folder_path="/a", name="b")
    assert len(reached) == 1
    call("list_directory")
    call("create_directory", folder_path="/a", name="b", nas_name="office")
    assert len(reached) == 3


class TestRaces:
    """What another request or the command line does in the middle of a change."""

    def test_a_request_that_waited_needs_its_session_still(self, site):
        real, seen = site.portal.account.session_user, []

        def ended_while_waiting(token):
            seen.append(token)
            return real(token) if len(seen) == 1 else None

        site.portal.account.session_user = ended_while_waiting
        body = {"name": "x", "profile": "full", "nas": None}
        assert site.call("POST", "keys", body).status_code == 401
        assert len(seen) == 2 and site.portal.keys.entries() == []

    def test_password_change_does_not_undo_a_reset(self, site, monkeypatch):
        account = site.portal.account
        real = account._record

        def reset_meanwhile(*args):
            account.reset()
            return real(*args)

        monkeypatch.setattr(account, "_record", reset_meanwhile)
        body = {"current": PASSWORD, "new": PASSWORD + "2"}
        assert site.call("POST", "password", body).status_code == 403
        assert account.needs_setup()

    def test_sign_in_with_a_password_that_just_changed(self, site):
        account = site.portal.account
        old = account.verify("tony", PASSWORD)
        account.change_password(PASSWORD, PASSWORD + "2")
        assert account.session_user(account.open_session(old)) is None

    def test_import_can_be_repeated_when_keys_cannot_be_changed(self, site, monkeypatch):
        TestReview().env(site, monkeypatch)
        body = {"name": "default", "new_name": "home"}

        def broken(*args):
            raise StoreError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(site.portal.keys, "rename_nas", broken)
            assert site.call("POST", "nas/import", body).status_code == 500
        assert site.config.nas_store.entries() == {}
        site.ok("POST", "nas/import", body)

    def test_write_paths_are_checked_before_the_login(self, site):
        before = len(FakeDsm.logins)
        bad = {**HOME, "write_paths": ["relative"]}
        assert site.call("POST", "nas", bad).status_code == 400
        assert len(FakeDsm.logins) == before


    def test_a_lost_key_file_stays_closed(self, site, monkeypatch):
        """Importing a NAS must not write a new file that requires no key."""
        site.ok("POST", "keys", {"name": "x", "profile": "full", "nas": None})
        site.ok("POST", "keys/require", {"required": True})
        TestReview().env(site, monkeypatch)
        assert site.portal.keys.required
        (site.config.data_dir / "api_keys.json").unlink()
        body = {"name": "default", "new_name": "home"}
        assert site.call("POST", "nas/import", body).status_code == 500
        assert site.http.post("/mcp").status_code in (401, 503)
        assert site.reached_mcp == [] and site.config.nas_store.entries() == {}


def test_a_key_file_lost_before_it_was_ever_read(tmp_path):
    keys = ApiKeyStore(tmp_path / "api_keys.json")
    keys.create("x", profile="full", nas=None)
    keys.set_required(True)
    (tmp_path / "api_keys.json").unlink()
    with pytest.raises(StoreError, match="disappeared"):
        assert keys.required
    with pytest.raises(StoreError, match="disappeared"):
        keys.create("y", profile="full", nas=None)


def test_a_read_stays_on_the_nas_it_was_resolved_to(site, monkeypatch):
    """The first NAS is removed between the login for a call and its handler."""
    server, seen = site.server, []
    for nas in (HOME, TestReview.OFFICE):
        site.ok("POST", "nas", nas)
    tool, _ = server._tool_registry["list_shares"]

    async def handler(arguments):
        seen.append(server._get_base_url(arguments))
        return [types.TextContent(type="text", text="done")]

    server._tool_registry["list_shares"] = (tool, handler)
    server.sessions.pop(HOME["url"])
    real = server._get_base_url

    def removed_after(arguments, **kwargs):
        url = real(arguments, **kwargs)
        if not arguments.get("base_url"):
            server.disconnect_nas("home")
        return url

    monkeypatch.setattr(server, "_get_base_url", removed_after)
    asyncio.run(server._dispatch_tool("list_shares", {}))
    assert seen == [HOME["url"]]


def test_a_read_fails_when_its_nas_is_removed_before_the_login(site, monkeypatch):
    server = site.server
    for nas in (HOME, TestReview.OFFICE):
        site.ok("POST", "nas", nas)
    server.sessions.pop(HOME["url"])
    real = server._get_base_url

    def removed_before(arguments, **kwargs):
        server.disconnect_nas("home")
        return real(arguments, **kwargs)

    monkeypatch.setattr(server, "_get_base_url", removed_before)
    with pytest.raises(RuntimeError, match="just removed"):
        asyncio.run(server._dispatch_tool("list_shares", {}))


def test_no_nas_is_removed_while_the_keys_cannot_be_read(site):
    site.ok("POST", "nas", HOME)
    site.ok("POST", "keys", {"name": "x", "profile": "full", "nas": ["home"]})
    (site.config.data_dir / "api_keys.json").unlink()
    assert site.call("DELETE", "nas/home").status_code == 500
    assert "home" in site.config.nas_store.entries()


def test_a_session_outside_the_configuration_counts_as_another_nas(site):
    site.ok("POST", "nas", HOME)
    tool, _ = site.server._tool_registry["create_directory"]
    assert not site.server._nas_is_ambiguous(tool, {})
    site.server.sessions["http://other.lan:5000"] = "sid"
    assert site.server._nas_is_ambiguous(tool, {})


def test_import_keeps_an_empty_write_limit(site, monkeypatch):
    monkeypatch.setattr(site.config, "file_station_write_paths", ("/media",), raising=False)
    site.config.nas_configs["attic"] = {
        "base_url": "http://attic.lan", "username": "mcp", "password": "secret-pw",
        "verify_ssl": True, "filestation_write_paths": (),
    }  # fmt: skip
    site.ok("POST", "nas/import", {"name": "attic"})
    assert site.config.file_station_write_paths_for("http://attic.lan") == ()
    edit = {"url": "http://attic.lan", "username": "mcp", "verify_ssl": True, "note": "x"}
    site.ok("PUT", "nas/attic", {**edit, "write_paths": []})
    assert site.config.file_station_write_paths_for("http://attic.lan") == ()
    site.ok("PUT", "nas/attic", {**edit, "write_paths": ["/a"]})
    site.ok("PUT", "nas/attic", {**edit, "write_paths": []})
    assert site.config.file_station_write_paths_for("http://attic.lan") == ("/media",)


def test_manual_mode_keeps_the_oldest_session(site, monkeypatch):
    for nas in (HOME, TestReview.OFFICE):
        site.ok("POST", "nas", nas)
    monkeypatch.setattr(site.config, "auto_login", False)
    first = site.server.sessions.pop(HOME["url"])
    site.server.sessions[HOME["url"]] = first
    assert site.server._get_base_url({}) == TestReview.OFFICE["url"]


class TestActivity:
    def test_a_refused_twin_does_not_hide_an_unfinished_call(self, site):
        def record(outcome, **extra):
            site.server.audit.record(
                tool="delete", arguments={"path": "/a/b"}, risk="destructive",
                outcome=outcome, duration_ms=None, extra=extra,
            )  # fmt: skip

        record("started", call="1")
        record("rejected_by_key")
        record("started", call="2")
        record("ok", call="2")
        shown = [entry["outcome"] for entry in site.ok("GET", "activity")["entries"]]
        assert shown[:-1] == ["ok", "rejected_by_key", "started"]  # the last is the setup

    def test_filler_does_not_hide_who_was_deleted(self, site, monkeypatch):
        monkeypatch.setattr(site.config, "confirm_mode", "off")
        server = site.server
        tool, _ = server._tool_registry["synology_delete_user"]

        async def handler(arguments):
            return [types.TextContent(type="text", text="done")]

        server._tool_registry["synology_delete_user"] = (tool, handler)
        site.ok("POST", "nas", HOME)
        filler = {f"x{i}": "y" * 500 for i in range(100)}
        asyncio.run(server._dispatch_tool("synology_delete_user", {**filler, "name": "bob"}))
        records = [json.loads(line) for line in server.audit.path.read_text().splitlines()]
        ours = [entry for entry in records if entry["tool"] == "synology_delete_user"]
        assert [entry["outcome"] for entry in ours] == ["started", "ok"]
        assert all(entry["args"]["name"] == "bob" for entry in ours)
        assert ours[0]["call"] == ours[1]["call"]

    def test_shows_who_did_what_newest_first(self, site):
        site.ok("POST", "nas", HOME)
        record = site.server.audit.record
        call = {"tool": "delete", "arguments": {"path": "/a/b"}, "risk": "destructive"}
        record(**call, outcome="started", duration_ms=None, event="tool_intent")
        record(**call, outcome="ok", duration_ms=1.0)
        record(**call, outcome="started", duration_ms=None, event="tool_intent")
        record(tool="list_shares", arguments={}, risk="read", outcome="ok", duration_ms=1.0)
        every = site.ok("GET", "activity")["entries"]
        assert [(e["tool"], e["outcome"], e["target"]) for e in every] == [
            ("list_shares", "ok", None),
            ("delete", "started", "/a/b"),  # its result was never recorded
            ("delete", "ok", "/a/b"),
            ("portal.nas_add", "ok", "home"),
            ("portal.setup", "ok", None),
        ]
        changes = site.ok("GET", "activity?changes=1")["entries"]
        assert [e["tool"] for e in changes] == [e["tool"] for e in every[1:]]

    def test_damaged_lines_rotation_and_no_log(self, site, tmp_path):
        log = tmp_path / "audit.jsonl"
        log.rename(tmp_path / "audit.jsonl.1")
        log.write_bytes(b'{"tool":"x","outcome":"ok"}\nnot json\n[1]\n\xff\xfe\n')
        tools = [e["tool"] for e in site.ok("GET", "activity")["entries"]]
        assert tools == ["x", "portal.setup"]
        log.unlink()
        (tmp_path / "audit.jsonl.1").unlink()
        assert site.ok("GET", "activity") == {"enabled": True, "entries": []}

    def test_a_huge_call_hides_nothing(self, site):
        record = site.server.audit.record
        done = {"outcome": "ok", "duration_ms": 1.0}
        record(tool="delete", arguments={"path": "/a/evil"}, risk="destructive", **done)
        many = {"x": ["y" * 20] * 60_000, **{f"k{i}": 1 for i in range(50_000)}}
        record(tool="list_shares", arguments=many, risk="read", **done)
        record(tool="t" * 2_000_000, arguments={"path": "p" * 2_000_000}, risk="read", **done)
        for _ in range(6000):  # more than a megabyte of ordinary reads
            with open(site.server.audit.path, "a") as log:
                log.write(json.dumps({"tool": "x", "risk": "read", "pad": "z" * 200}) + "\n")
        assert site.ok("GET", "activity?changes=1")["entries"][0]["target"] == "/a/evil"
        lines = site.server.audit.path.read_text().splitlines()
        assert max(map(len, lines)) < 20_000

    def test_limit(self, site):
        for _ in range(210):
            site.server.audit.record(
                tool="x", arguments={}, risk="read", outcome="ok", duration_ms=None
            )
        assert len(site.ok("GET", "activity")["entries"]) == 200
