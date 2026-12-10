import time

import pytest

import app
import config
import uploads_log
import youtube_auth
import youtube_upload


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A staged 1 MB vault in a temporary project root. YouTube is mocked."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "VIEWER_DIR", tmp_path / "work" / "viewer")
    monkeypatch.setattr(app, "_log_path", lambda: tmp_path / "uploads_log.json")
    monkeypatch.setattr(youtube_auth, "get_credentials", lambda label: object())

    folder = tmp_path / "work" / "abc123def456"
    folder.mkdir(parents=True)
    video = folder / "v.upload.mp4"
    video.write_bytes(b"\0" * 1024 * 1024)
    source = tmp_path / "input.bin"
    source.write_bytes(b"input")

    api = app.Api()
    logged = api.log_encode_result({
        "upload_path": str(video), "file_id": folder.name, "inputs": [str(source)],
        "file_size_bytes": 1024 * 1024, "local_policy": "delete_after_upload"})
    assert logged["ok"], logged
    entry = logged["entry"]
    entry_id = entry if isinstance(entry, str) else entry.get("id") or entry.get("entry_id")
    return api, entry_id, folder, source


def upload(api, entry_id, delete_local):
    res = api.start_upload(entry_id, "Test", "unlisted", "me", delete_local)
    assert res["ok"], res
    end = time.time() + 10
    while (api.get_upload_status()["state"] == "uploading" or api._busy) and time.time() < end:
        time.sleep(0.01)
    return api.get_upload_status()


@pytest.mark.parametrize("delete_local", [True, False])
def test_successful_upload(vault, monkeypatch, delete_local):
    api, entry_id, folder, source = vault
    monkeypatch.setattr(youtube_upload, "upload_private", lambda *a, **k: "abcdefghijk")
    status = upload(api, entry_id, delete_local)
    assert status["state"] == "done" and status["warning"] is None, status
    assert folder.exists() is not delete_local
    assert (folder / "v.upload.mp4").exists() is not delete_local
    assert source.exists()


def test_failed_upload_keeps_files(vault, monkeypatch):
    api, entry_id, folder, source = vault

    def boom(*a, **k):
        raise youtube_upload.UploadError("network down")

    monkeypatch.setattr(youtube_upload, "upload_private", boom)
    assert upload(api, entry_id, True)["state"] == "failed"
    assert (folder / "v.upload.mp4").exists() and source.exists()
    assert not uploads_log.get_entry(entry_id, path=app._log_path()).get("video_id")


def test_log_failure_after_upload_keeps_files(vault, monkeypatch):
    api, entry_id, folder, _ = vault

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(youtube_upload, "upload_private", lambda *a, **k: "abcdefghijk")
    monkeypatch.setattr(uploads_log, "set_video_id", boom)
    status = upload(api, entry_id, True)
    assert status["state"] == "done" and status["video_id"] == "abcdefghijk"
    assert status["url"] and status["warning"]
    assert (folder / "v.upload.mp4").exists()


def test_stored_policy_used_by_default(vault, monkeypatch):
    api, entry_id, folder, source = vault
    monkeypatch.setattr(youtube_upload, "upload_private", lambda *a, **k: "abcdefghijk")
    assert upload(api, entry_id, None)["state"] == "done"
    assert not folder.exists() and source.exists()
