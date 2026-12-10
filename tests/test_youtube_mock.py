"""Step 6 tests. googleapiclient and keyring are mocked; sockets are blocked."""
import json
import socket
from unittest.mock import MagicMock

import httplib2
import pytest
from googleapiclient.errors import HttpError

import youtube_auth
import youtube_upload as yu


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "abc.upload.mp4"
    p.write_bytes(b"x" * 100)
    return str(p)


@pytest.fixture
def api(monkeypatch):
    """Mocked YouTube client; returns the request whose next_chunk the test controls."""
    build = MagicMock()
    monkeypatch.setattr(yu, "build", build)
    monkeypatch.setattr(yu, "MediaFileUpload", MagicMock())
    monkeypatch.setattr(yu, "get_credentials", MagicMock())
    monkeypatch.setattr(yu.time, "sleep", MagicMock())
    request = build.return_value.videos.return_value.insert.return_value
    request.build = build
    return request


def http_error(code, reason):
    body = {"error": {"errors": [{"reason": reason}]}}
    return HttpError(httplib2.Response({"status": code}), json.dumps(body).encode())


def test_token_stored_and_loaded(monkeypatch):
    store = {}
    ring = MagicMock()
    ring.set_password.side_effect = lambda s, u, v: store.update({(s, u): v})
    ring.get_password.side_effect = lambda s, u: store.get((s, u))
    monkeypatch.setattr(youtube_auth, "keyring", ring)
    creds = youtube_auth.Credentials("access", refresh_token="refresh", client_id="id",
                                     client_secret="secret",
                                     token_uri="https://oauth2.googleapis.com/token")
    flow = MagicMock()
    flow.from_client_secrets_file.return_value.run_local_server.return_value = creds
    monkeypatch.setattr(youtube_auth, "InstalledAppFlow", flow)
    monkeypatch.setattr(youtube_auth.Credentials, "refresh",
                        lambda self, request: setattr(self, "token", "new-access"))

    youtube_auth.authorize_new_account("main", "secret.json")
    assert "access" not in json.loads(store[("VideoVault", "main")]).values()
    loaded = youtube_auth.get_credentials("main")
    assert (loaded.refresh_token, loaded.token) == ("refresh", "new-access")


def test_success_returns_video_id(api, video):
    api.next_chunk.side_effect = [(MagicMock(resumable_progress=50), None), (None, {"id": "abcdefghijk"})]
    seen = []
    assert yu.upload_private(video, "t", "", "main", lambda s, t: seen.append((s, t))) == "abcdefghijk"
    assert seen == [(50, 100), (100, 100)]


def test_quota_no_retry(api, video):
    api.next_chunk.side_effect = http_error(403, "quotaExceeded")
    with pytest.raises(yu.QuotaExceeded):
        yu.upload_private(video, "t", "", "main")
    assert api.next_chunk.call_count == 1


def test_401_needs_auth(api, video):
    api.next_chunk.side_effect = http_error(401, "authError")
    with pytest.raises(youtube_auth.AuthNeeded):
        yu.upload_private(video, "t", "", "main")
    assert api.next_chunk.call_count == 1


def test_long_title_rejected_before_network(api, video):
    with pytest.raises(yu.UploadError):
        yu.upload_private(video, "t" * 101, "", "main")
    api.build.assert_not_called()
    yu.get_credentials.assert_not_called()


def test_network_error_retries_three_times(api, video):
    api.next_chunk.side_effect = ConnectionResetError()
    with pytest.raises(yu.UploadError):
        yu.upload_private(video, "t", "", "main")
    assert api.next_chunk.call_count == 4
    assert [c.args[0] for c in yu.time.sleep.call_args_list] == [2, 4, 8]


def test_app_finds_file_and_records_id(tmp_path, monkeypatch):
    app = pytest.importorskip("app")
    folder = tmp_path / "VideoVault_1234"
    folder.mkdir()
    (folder / "abc.upload.mp4").write_bytes(b"x")
    entry = {"id": "e1", "local_file_name": "abc.upload.mp4", "file_size_bytes": 1}
    saved = MagicMock()
    monkeypatch.setattr(app.uploads_log, "list_entries", lambda path=None: [entry])
    monkeypatch.setattr(app.uploads_log, "set_video_id", saved)
    monkeypatch.setattr(app, "_log_path", lambda: tmp_path / "log.json")
    monkeypatch.setattr(yu, "upload_private", lambda *a: "abcdefghijk")
    api_obj = app.Api()
    api_obj._location = str(tmp_path)
    assert api_obj.start_youtube_upload("e1", "main", "t")["ok"]
    assert saved.call_args.args[:2] == ("e1", "abcdefghijk")
    assert not api_obj._busy
