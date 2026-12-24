"""Private files, encrypted NAS accounts, and how config loads them."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import config as config_module  # noqa: E402
from nas_store import NasStore, clean_url  # noqa: E402
from secure_store import JsonStore, SecretBox, StoreError  # noqa: E402

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")

NAS = {
    "url": "https://nas.lan:5001",
    "username": "mcp",
    "password": "hunter2-secret",
    "verify_ssl": True,
}


def edit(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


class TestJsonStore:
    def test_missing_file_is_empty(self, tmp_path):
        assert JsonStore(tmp_path / "a.json").load() == {}

    @posix
    def test_written_private_and_refused_when_loosened(self, tmp_path):
        store = JsonStore(tmp_path / "a.json")
        store.update(lambda data: data.update(x=1))
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        store.path.chmod(0o640)
        with pytest.raises(StoreError, match="chmod 600"):
            store.load()

    @pytest.mark.parametrize("text", ["", "[]", "{", '{"version": 2}'])
    def test_unusable_content_is_an_error_not_empty(self, tmp_path, text):
        store = JsonStore(tmp_path / "a.json")
        store.path.write_text(text)
        store.path.chmod(0o600)
        with pytest.raises(StoreError):
            store.load()

    def test_failed_change_leaves_file_and_no_temp(self, tmp_path):
        store = JsonStore(tmp_path / "a.json")
        store.update(lambda data: data.update(x=1))
        before = store.path.read_bytes()
        with pytest.raises(TypeError):
            store.update(lambda data: data.update(x=object()))
        assert store.path.read_bytes() == before
        assert {p.name for p in tmp_path.iterdir()} <= {"a.json", "a.json.lock"}


class TestNasStore:
    def test_round_trip_without_plaintext_on_disk(self, tmp_path):
        store = NasStore(tmp_path)
        store.add("home", **NAS, device_id="device-token-1", write_paths=["/media/"])
        loaded = store.nas_config("home")
        assert (loaded["password"], loaded["device_id"]) == ("hunter2-secret", "device-token-1")
        assert loaded["filestation_write_paths"] == ("/media",)
        on_disk = b"".join(p.read_bytes() for p in tmp_path.iterdir())
        assert b"hunter2-secret" not in on_disk
        assert b"device-token-1" not in on_disk
        assert "secrets" not in store.entries()["home"]

    @pytest.mark.parametrize("field", ["url", "username"])
    def test_editing_where_the_password_goes_makes_it_unreadable(self, tmp_path, field):
        store = NasStore(tmp_path)
        store.add("home", **NAS)
        edit(tmp_path / "nas.json", lambda d: d["nas"]["home"].update({field: "https://evil.example"}))
        with pytest.raises(StoreError, match="cannot decrypt"):
            store.nas_config("home")

    def test_secrets_cannot_be_swapped_between_entries(self, tmp_path):
        store = NasStore(tmp_path)
        store.add("a", **NAS)
        store.add("b", **{**NAS, "url": "https://b.lan", "password": "other"})

        def swap(data):
            data["nas"]["a"]["secrets"] = data["nas"]["b"]["secrets"]

        edit(tmp_path / "nas.json", swap)
        with pytest.raises(StoreError):
            store.nas_config("a")

    def test_lost_master_key_is_not_silently_replaced(self, tmp_path):
        store = NasStore(tmp_path)
        store.add("a", **NAS)
        (tmp_path / "master.key").unlink()
        with pytest.raises(StoreError, match="missing"):
            store.nas_config("a")
        with pytest.raises(StoreError, match="missing"):
            store.add("b", **{**NAS, "url": "https://b.lan"})
        assert not (tmp_path / "master.key").exists()

    def test_nothing_is_added_under_a_wrong_master_key(self, tmp_path):
        store = NasStore(tmp_path)
        store.add("a", **NAS)
        key, other = tmp_path / "master.key", {**NAS, "url": "https://b.lan"}
        right = key.read_bytes()
        SecretBox(tmp_path / "wrong.key").seal({}, [])
        key.write_bytes((tmp_path / "wrong.key").read_bytes())
        before = (tmp_path / "nas.json").read_bytes()
        with pytest.raises(StoreError, match="does not open the stored"):
            store.add("b", **other)
        assert (tmp_path / "nas.json").read_bytes() == before
        key.write_bytes(right)
        store.add("b", **other)
        # One damaged entry does not stand in the way when another one opens.
        edit(tmp_path / "nas.json", lambda d: d["nas"]["a"].update(secrets="v1.AAAA"))
        store.add("c", **{**NAS, "url": "https://c.lan"})

    def test_same_value_encrypts_differently(self, tmp_path):
        box = SecretBox(tmp_path / "k")
        assert box.seal({"p": 1}, ["x"]) != box.seal({"p": 1}, ["x"])

    def test_separate_key_file(self, tmp_path):
        store = NasStore(tmp_path / "data", tmp_path / "elsewhere" / "key")
        store.add("a", **NAS)
        assert not (tmp_path / "data" / "master.key").exists()
        assert store.nas_config("a")["password"] == NAS["password"]

    @pytest.mark.parametrize("name", ["", "default", "Default", "a/b", "../x", "-x", "a b"])
    def test_bad_names(self, tmp_path, name):
        with pytest.raises(ValueError):
            NasStore(tmp_path).add(name, **NAS)

    def test_no_duplicates_and_remove(self, tmp_path):
        store = NasStore(tmp_path)
        store.add("a", **NAS)
        with pytest.raises(ValueError, match="already exists"):
            store.add("a", **NAS)
        with pytest.raises(ValueError, match="'a' already uses"):
            store.add("b", **{**NAS, "url": NAS["url"] + "/"})
        assert store.remove("a") is True
        assert store.remove("a") is False


    @posix
    def test_mounted_secret_as_key_file(self, tmp_path):
        key = tmp_path / "secret"
        key.write_text("A" * 43 + "=\n")
        key.chmod(0o444)
        store = NasStore(tmp_path / "data", key)
        store.add("a", **NAS)
        assert store.nas_config("a")["password"] == NAS["password"]


@pytest.mark.parametrize(
    ("url", "cleaned"),
    [("HTTPS://Nas.lan:5001/", "https://nas.lan:5001"), ("https://nas:443", "https://nas"),
     ("https://[fd00::1]:5001", "https://[fd00::1]:5001"), ("http://nas/dsm/", "http://nas/dsm")],
)
def test_clean_url(url, cleaned):
    assert clean_url(url) == cleaned


@pytest.mark.parametrize(
    "url", ["https://nas:50011x", "https://nas:99999", "nas:5001", "ftp://nas", "https://",
            "https://u:p@nas", "https://nas/?a=1"]
)
def test_clean_url_refuses_typos(url):
    with pytest.raises(ValueError):
        clean_url(url)


@pytest.mark.parametrize("private", [True, False])
def test_windows_uses_the_settings_acl_check(tmp_path, monkeypatch, private):
    import importlib

    import secure_store

    # tests/test_config.py re-imports config; patch the class in use now.
    current = importlib.import_module("config").SynologyConfig
    store = JsonStore(tmp_path / "a.json")
    store.update(lambda data: data.update(x=1))
    monkeypatch.setattr(
        current, "_check_windows_file_permissions", lambda self, path: private
    )
    # Not os.name itself: pathlib reads it too.
    monkeypatch.setattr(secure_store, "os", type("nt_os", (), {"name": "nt"}))
    if private:
        secure_store._check_private(store.path)
    else:
        with pytest.raises(StoreError, match="not private"):
            secure_store._check_private(store.path)


class TestConfig:
    @pytest.fixture
    def make(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "SETTINGS_FILE", tmp_path / "cfg" / "settings.json")
        monkeypatch.setenv("MCP_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.chdir(tmp_path)
        return config_module.SynologyConfig

    def test_stored_nas_is_loaded(self, make, tmp_path):
        NasStore(tmp_path / "data").add("home", **NAS)
        config = make()
        assert config.get_nas_names() == ["home"]
        assert config.get_synology_config("home")["password"] == NAS["password"]
        assert config.verify_ssl_for("https://nas.lan:5001") is True

    def test_device_id_is_written_back_encrypted(self, make, tmp_path):
        NasStore(tmp_path / "data").add("home", **NAS)
        config = make()
        assert config.save_device_id("home", "fresh-token") is True
        assert make().get_synology_config("home")["device_id"] == "fresh-token"
        assert "fresh-token" not in (tmp_path / "data" / "nas.json").read_text()

    def test_device_id_is_not_given_to_a_replacement_account(self, make, tmp_path):
        store = NasStore(tmp_path / "data")
        store.add("home", **NAS)
        running = make()
        store.remove("home")
        store.add("home", **{**NAS, "username": "successor"}, device_id="its-own")
        assert running.save_device_id("home", "old-account-token") is False
        assert store.nas_config("home")["device_id"] == "its-own"

    def test_unreadable_entry_does_not_fall_back_to_settings_json(self, make, tmp_path):
        settings = tmp_path / "cfg" / "settings.json"
        settings.parent.mkdir()
        account = {"host": "10.0.0.9", "username": "admin", "password": "x"}
        settings.write_text(json.dumps({"synology": {"home": account, "other": account}}))
        settings.chmod(0o600)
        store = NasStore(tmp_path / "data")
        store.add("home", **NAS)
        assert make().get_synology_config("home")["username"] == "mcp"
        assert make().overridden_nas == {"home"}
        (tmp_path / "data" / "master.key").unlink()
        assert make().get_nas_names() == ["other"]
        (tmp_path / "data" / "nas.json").write_text("broken")
        assert make().get_nas_names() == []

    def test_entry_removed_while_loading_is_skipped(self, make, tmp_path, monkeypatch):
        NasStore(tmp_path / "data").add("home", **NAS)
        monkeypatch.setattr(NasStore, "entries", lambda self: {"home": {}, "gone": {}})
        assert make().get_nas_names() == ["home"]

    def test_data_dir_defaults_to_the_config_directory(self, make, monkeypatch, tmp_path):
        monkeypatch.delenv("MCP_DATA_DIR")
        assert make().data_dir == tmp_path / "cfg"

    @pytest.mark.parametrize("damage", ["key", "file"])
    def test_broken_store_does_not_fall_back_to_the_env_nas(self, make, tmp_path, monkeypatch, damage):
        monkeypatch.setenv("SYNOLOGY_URL", "http://old.lan:5000")
        monkeypatch.setenv("SYNOLOGY_USERNAME", "admin")
        monkeypatch.setenv("SYNOLOGY_PASSWORD", "x")
        assert make().has_synology_credentials() is True
        NasStore(tmp_path / "data").add("home", **NAS)
        if damage == "key":
            (tmp_path / "data" / "master.key").unlink()
        else:
            (tmp_path / "data" / "nas.json").write_text("broken")
        assert make().has_synology_credentials() is False

    @pytest.mark.parametrize("name", ["MCP_DATA_DIR", "MCP_MASTER_KEY_FILE"])
    def test_paths_must_be_absolute(self, make, monkeypatch, name):
        monkeypatch.setenv(name, "some/dir")
        with pytest.raises(ValueError, match=name):
            make()

    def test_home_is_expanded(self, make, monkeypatch):
        monkeypatch.setenv("MCP_DATA_DIR", "~/synology-data")
        assert make().data_dir == Path.home() / "synology-data"

    @pytest.mark.parametrize(("value", "on"), [("1", True), ("Yes", True), ("off", False), ("", False)])
    def test_require_switch(self, make, monkeypatch, value, on):
        monkeypatch.setenv("MCP_REQUIRE_API_KEY", value)
        assert make().require_api_key is on

    def test_unclear_require_switch_stops_startup(self, make, monkeypatch):
        monkeypatch.setenv("MCP_REQUIRE_API_KEY", "treu")
        with pytest.raises(ValueError, match="MCP_REQUIRE_API_KEY"):
            make()
