"""File Station and Download Station log in again when DSM drops the session."""

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import auth.synology_auth as synology_auth  # noqa: E402
from downloadstation.synology_downloadstation import SynologyDownloadStation  # noqa: E402
from filestation.synology_filestation import SynologyFileStation  # noqa: E402

URL = "https://nas.example:5001"


class Dsm:
    """Accepts only the new session; relogin hands that one out."""

    def __init__(self, monkeypatch, code, relogin=True):
        self.sids = []
        self.code = code
        self.auth = Mock(current_session_id="new-sid", current_syno_token="new-token")
        self.auth.relogin.return_value = relogin
        monkeypatch.setattr(synology_auth, "get_auth_for_url", lambda url: self.auth)
        for method in ("get", "post"):
            monkeypatch.setattr(requests, method, self.answer)

    def answer(self, url, params=None, data=None, headers=None, **_):
        sent = params or data
        self.sids.append((sent["_sid"], (headers or {}).get("X-SYNO-TOKEN")))
        body = {"success": True, "data": {"files": [{"isdir": True}], "shares": [], "tasks": []}}
        if sent["_sid"] != "new-sid":
            body = {"success": False, "error": {"code": self.code}}
        return Mock(json=lambda: body, raise_for_status=lambda: None)


CALLS = {
    "files": (SynologyFileStation, lambda s: s._make_request("SYNO.FileStation.List", "2", "list")),
    "tasks": (SynologyDownloadStation, lambda s: s._make_request("SYNO.DownloadStation2.Task", "2", "list")),
    "create": (SynologyDownloadStation, lambda s: s._make_request("SYNO.DownloadStation2.Task", "2", "create")),
    "destination": (SynologyDownloadStation, lambda s: s._check_destination_exists("downloads") or 1 / 0),
    "downloaded": (SynologyDownloadStation, lambda s: s.list_downloaded_files("downloads")),
}


@pytest.mark.parametrize("name", CALLS)
@pytest.mark.parametrize("code", [106, 107, 119])
def test_logs_in_again_once(monkeypatch, name, code):
    dsm = Dsm(monkeypatch, code)
    service, call = CALLS[name]
    call(service(URL, "old-sid", syno_token="old-token"))
    assert dsm.sids == [("old-sid", "old-token"), ("new-sid", "new-token")]
    dsm.auth.relogin.assert_called_once_with("old-sid")


@pytest.mark.parametrize("name", ["files", "tasks"])
def test_other_errors_and_failed_logins_are_not_repeated(monkeypatch, name):
    service, call = CALLS[name]
    dsm = Dsm(monkeypatch, 105)
    with pytest.raises(Exception, match="105"):
        call(service(URL, "old-sid"))
    dsm.auth.relogin.assert_not_called()
    dsm = Dsm(monkeypatch, 106, relogin=False)
    with pytest.raises(Exception, match="106"):
        call(service(URL, "old-sid"))
    assert len(dsm.sids) == 1


def test_network_error_does_not_show_the_session(monkeypatch):
    def fail(url, **_):
        raise requests.ConnectionError(f"failed: {url}?_sid=old-sid&api=x")

    monkeypatch.setattr(requests, "get", fail)
    with pytest.raises(Exception, match="Network error") as caught:
        CALLS["tasks"][1](SynologyDownloadStation(URL, "old-sid"))
    assert "old-sid" not in str(caught.value)


@pytest.mark.parametrize("code", [106, 107, 119])
def test_create_file_sends_the_whole_content_again(monkeypatch, code):
    dsm = Dsm(monkeypatch, code)
    sent = []

    def post(self, url, files, data, headers, **_):
        sid = url.split("_sid=")[1]
        sent.append((sid, headers["X-SYNO-TOKEN"], files["file"][1].read(), data["overwrite"]))
        ok = {"success": True} if sid == "new-sid" else {"success": False, "error": {"code": code}}
        return Mock(json=lambda: ok, raise_for_status=lambda: None)

    monkeypatch.setattr(requests.Session, "post", post)
    service = SynologyFileStation(URL, "old-sid", syno_token="old-token")
    assert service.create_file("/media/a.txt", "hello")["success"]
    assert sent == [
        ("old-sid", "old-token", b"hello", "false"),
        ("new-sid", "new-token", b"hello", "false"),
    ]
    dsm.auth.relogin.assert_called_once_with("old-sid")


@pytest.mark.parametrize("call", ["create", "read"])
def test_a_failed_transfer_does_not_show_the_session(monkeypatch, call):
    Dsm(monkeypatch, 119)

    def transfer(*args, **kwargs):
        url = next(a for a in args if isinstance(a, str))
        response = requests.Response()
        response._content_consumed = True  # nothing left to close
        response.url = requests.Request("GET", url, params=kwargs.get("params")).prepare().url
        response.status_code, response.reason = 200, "OK"
        response._content = b'{"success": false, "error": {"code": 119}}'
        if "new-sid" in response.url:
            response.status_code, response.reason = 503, "Busy"
        return response

    service = SynologyFileStation(URL, "old-sid")
    if call == "create":
        monkeypatch.setattr(requests.Session, "post", transfer)
        with pytest.raises(requests.HTTPError, match="503") as caught:
            service.create_file("/media/a.txt", "hello")
    else:
        service.session_id = "new-sid"
        monkeypatch.setattr(service, "get_file_info", lambda path: {"type": "file", "size": 1})
        monkeypatch.setattr(requests, "get", transfer)
        with pytest.raises(requests.HTTPError, match="503") as caught:
            service.get_file_content("/media/a.txt")
    assert "new-sid" not in str(caught.value)


@pytest.mark.parametrize("name", ["files", "tasks"])
def test_a_session_renewed_by_another_call_is_not_replaced(monkeypatch, name):
    dsm = Dsm(monkeypatch, 119)
    service = CALLS[name][0](URL, "old-sid")
    answer = requests.get

    def overtaken(url, **kwargs):
        result = answer(url, **kwargs)
        service.session_id = "new-sid"  # the other call finished first
        return result

    monkeypatch.setattr(requests, "get", overtaken)
    CALLS[name][1](service)
    dsm.auth.relogin.assert_called_once_with("old-sid")
    assert [sid for sid, _ in dsm.sids] == ["old-sid", "new-sid"]
