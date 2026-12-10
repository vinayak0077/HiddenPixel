import json

import pytest

import uploads_log as ul


def make_entry(**over):
    e = {
        "title": "Vault - report.pdf - part 01 of 01",
        "local_file_name": "report_master.mkv",
        "date": "2026-12-09T10:30:00Z",
        "file_size_bytes": 123456,
        "file_id": "file-abc-001",
    }
    e.update(over)
    return e


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "uploads_log.json"


def test_new_log_from_nothing(log_path):
    assert not log_path.exists()
    data = ul.load_log(log_path)
    assert data == {"format_version": ul.LOG_FORMAT_VERSION, "entries": []}
    assert ul.list_entries(log_path) == []
    assert not log_path.exists()  # reading never creates the file


def test_add_and_read_back(log_path):
    stored = ul.add_entry(make_entry(manifest={"frames": 10}, metadata={"n": 1}), log_path)
    assert stored["entry_id"]
    assert stored["video_id"] is None and stored["youtube_url"] is None
    assert stored["created_at"] == stored["updated_at"]

    assert log_path.exists()
    assert not log_path.with_name("uploads_log.json.tmp").exists()

    got = ul.get_entry(stored["entry_id"], log_path)
    assert got == stored
    assert got["manifest"] == {"frames": 10}
    assert ul.list_entries(log_path) == [stored]

    on_disk = json.loads(log_path.read_text(encoding="utf-8"))
    assert on_disk["format_version"] == 1
    assert on_disk["entries"][0]["file_id"] == "file-abc-001"


def test_set_video_id(log_path):
    stored = ul.add_entry(make_entry(), log_path)
    upd = ul.set_video_id(stored["entry_id"], "dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ", log_path)
    assert upd["video_id"] == "dQw4w9WgXcQ"
    assert upd["youtube_url"] == "https://youtu.be/dQw4w9WgXcQ"
    assert upd["updated_at"] > stored["updated_at"]
    assert ul.get_entry(stored["entry_id"], log_path)["video_id"] == "dQw4w9WgXcQ"


def test_unknown_entry_id(log_path):
    with pytest.raises(ul.EntryNotFoundError):
        ul.get_entry("nope", log_path)


def test_duplicate_file_id_rejected(log_path):
    ul.add_entry(make_entry(), log_path)
    with pytest.raises(ul.DuplicateFileIdError):
        ul.add_entry(make_entry(title="Other title"), log_path)
    assert len(ul.list_entries(log_path)) == 1


@pytest.mark.parametrize("bad_name", ["passphrase", "Password", "TOKEN", "Secret", "key"])
def test_nested_secret_named_field_rejected(log_path, bad_name):
    with pytest.raises(ul.LogValidationError, match="forbidden"):
        ul.add_entry(make_entry(manifest={"settings": {"inner": [{bad_name: "x"}]}}), log_path)
    assert not log_path.exists()


def test_top_level_secret_field_rejected(log_path):
    with pytest.raises(ul.LogValidationError, match="forbidden"):
        ul.add_entry(make_entry(password="hunter2"), log_path)


def test_similar_but_allowed_names(log_path):
    # Only exact names are forbidden, so file_id / video_id style names are fine.
    ul.add_entry(make_entry(metadata={"keyframes": 3, "tokens_used": 0}), log_path)


def test_validation_of_required_fields(log_path):
    with pytest.raises(ul.LogValidationError):
        ul.add_entry({"title": "x"}, log_path)
    with pytest.raises(ul.LogValidationError):
        ul.add_entry(make_entry(date="2026-12-09T10:30:00"), log_path)  # no timezone
    with pytest.raises(ul.LogValidationError):
        ul.add_entry(make_entry(date="2026-12-09T10:30:00+05:30"), log_path)  # not UTC
    with pytest.raises(ul.LogValidationError):
        ul.add_entry(make_entry(file_size_bytes=-1), log_path)
    with pytest.raises(ul.LogValidationError):
        ul.add_entry(make_entry(file_size_bytes="12"), log_path)


def test_update_title_changes_updated_at(log_path):
    stored = ul.add_entry(make_entry(), log_path)
    upd = ul.update_title(stored["entry_id"], "New title", log_path)
    assert upd["title"] == "New title"
    assert upd["updated_at"] != stored["updated_at"]
    assert upd["updated_at"] > stored["updated_at"]
    assert upd["created_at"] == stored["created_at"]
    assert ul.get_entry(stored["entry_id"], log_path)["title"] == "New title"
    with pytest.raises(ul.LogValidationError):
        ul.update_title(stored["entry_id"], "   ", log_path)


@pytest.mark.parametrize(
    "content",
    ["{not json", "", '{"format_version": 99, "entries": []}', '{"format_version": 1}', "[]"],
)
def test_corrupt_file_raises_and_is_not_overwritten(log_path, content):
    log_path.write_text(content, encoding="utf-8")
    before = log_path.read_bytes()
    with pytest.raises(ul.LogCorruptError):
        ul.load_log(log_path)
    with pytest.raises(ul.LogCorruptError):
        ul.add_entry(make_entry(), log_path)
    with pytest.raises(ul.LogCorruptError):
        ul.update_title("x", "t", log_path)
    assert log_path.read_bytes() == before


def test_failure_during_write_leaves_original_intact(log_path, monkeypatch):
    first = ul.add_entry(make_entry(), log_path)
    before = log_path.read_bytes()

    def boom(src, dst):
        raise OSError("simulated failure")

    monkeypatch.setattr(ul.os, "replace", boom)
    with pytest.raises(OSError, match="simulated"):
        ul.add_entry(make_entry(file_id="file-abc-002"), log_path)
    with pytest.raises(OSError, match="simulated"):
        ul.update_title(first["entry_id"], "Changed", log_path)
    monkeypatch.undo()

    assert log_path.read_bytes() == before
    assert not log_path.with_name("uploads_log.json.tmp").exists()
    assert ul.list_entries(log_path) == [first]


def test_default_path_uses_config(tmp_path, monkeypatch):
    target = tmp_path / "uploads_log.json"
    monkeypatch.setattr(ul.config, "UPLOADS_LOG_PATH", target)
    stored = ul.add_entry(make_entry())
    assert target.exists()
    assert ul.get_entry(stored["entry_id"])["file_id"] == "file-abc-001"
