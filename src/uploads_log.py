"""Internal upload log for Video Vault (Build Update 1, B1).

Stores one record per encoded video in ``uploads_log.json``. Writes are atomic
(temp file in the same folder, then os.replace). A corrupt log is never
overwritten. The log never holds secrets: any key named passphrase, password,
token, secret or key (case-insensitive, at any depth) is rejected.

No network, no keyring, and .bin chunk files are never touched.
"""

import copy
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config

LOG_FORMAT_VERSION = 1
FORBIDDEN_KEY_NAMES = {"passphrase", "password", "token", "secret", "key"}

_REQUIRED_FIELDS = ("title", "local_file_name", "date", "file_size_bytes", "file_id")
_OPTIONAL_FIELDS = ("video_id", "youtube_url", "manifest", "metadata", "local_policy")

_lock = threading.Lock()


class LogError(Exception):
    """Base class for upload log errors."""


class LogCorruptError(LogError):
    """The log file exists but cannot be trusted. It is left untouched."""


class LogValidationError(LogError, ValueError):
    """An entry or field was rejected."""


class DuplicateFileIdError(LogValidationError):
    """An entry with this file_id is already in the log."""


class EntryNotFoundError(LogError, LookupError):
    """No entry has the requested entry_id."""


# ---------------------------------------------------------------- helpers

def _resolve(path):
    return Path(config.UPLOADS_LOG_PATH if path is None else path)


def _now_iso(after=None):
    """Current UTC time as ISO 8601. If `after` is given, the result is
    guaranteed to be strictly later than it."""
    now = datetime.now(timezone.utc)
    if after:
        try:
            prev = _parse_iso_utc(after)
            if now <= prev:
                now = prev + timedelta(microseconds=1)
        except LogValidationError:
            pass
    return now.isoformat()


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value.strip():
        raise LogValidationError("date must be a non-empty ISO 8601 UTC string")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise LogValidationError(f"date is not valid ISO 8601: {value!r}") from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise LogValidationError(f"date must be in UTC (end with Z or +00:00): {value!r}")
    return parsed


def _find_forbidden(obj, trail="entry"):
    """Return the path of the first forbidden key name found, or None."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{trail}.{k}"
            if isinstance(k, str) and k.lower() in FORBIDDEN_KEY_NAMES:
                return here
            found = _find_forbidden(v, here)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            found = _find_forbidden(v, f"{trail}[{i}]")
            if found:
                return found
    return None


def _check_no_secrets(obj):
    bad = _find_forbidden(obj)
    if bad:
        raise LogValidationError(
            f"Rejected: forbidden field name at '{bad}'. The upload log never "
            f"stores secrets (forbidden names: {sorted(FORBIDDEN_KEY_NAMES)})."
        )


def _require_str(name, value, allow_none=False):
    if value is None and allow_none:
        return
    if not isinstance(value, str) or not value.strip():
        raise LogValidationError(f"{name} must be a non-empty string")


def _validate_policy(policy):
    if policy not in ("keep", "delete_after_upload"):
        raise LogValidationError(
            f"local_policy must be 'keep' or 'delete_after_upload', got {policy!r}")


def _validate_entry(entry):
    if not isinstance(entry, dict):
        raise LogValidationError("entry must be a dict")
    _check_no_secrets(entry)
    missing = [f for f in _REQUIRED_FIELDS if f not in entry or entry[f] is None]
    if missing:
        raise LogValidationError(f"entry is missing required field(s): {missing}")
    unknown = set(entry) - set(_REQUIRED_FIELDS) - set(_OPTIONAL_FIELDS)
    if unknown:
        raise LogValidationError(f"entry has unknown field(s): {sorted(unknown)}")
    _validate_policy(entry.get("local_policy", "keep"))
    _require_str("title", entry["title"])
    _require_str("local_file_name", entry["local_file_name"])
    _require_str("file_id", entry["file_id"])
    _parse_iso_utc(entry["date"])
    size = entry["file_size_bytes"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise LogValidationError("file_size_bytes must be a non-negative integer")
    _require_str("video_id", entry.get("video_id"), allow_none=True)
    _require_str("youtube_url", entry.get("youtube_url"), allow_none=True)
    for name in ("manifest", "metadata"):
        val = entry.get(name)
        if val is not None and not isinstance(val, dict):
            raise LogValidationError(f"{name} must be a dict or None")


def _empty_log():
    return {"format_version": LOG_FORMAT_VERSION, "entries": []}


def _atomic_write(path, data):
    """Write JSON to <name>.tmp in the same folder, then os.replace.
    On any failure the original file is left intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _load_unlocked(path):
    if not path.exists():
        return _empty_log()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise LogCorruptError(f"Upload log is corrupt and was not modified: {path} ({exc})") from exc
    except OSError as exc:
        raise LogCorruptError(f"Upload log could not be read and was not modified: {path} ({exc})") from exc
    if (
        not isinstance(data, dict)
        or data.get("format_version") != LOG_FORMAT_VERSION
        or not isinstance(data.get("entries"), list)
        or not all(isinstance(e, dict) and isinstance(e.get("entry_id"), str) for e in data["entries"])
    ):
        raise LogCorruptError(
            f"Upload log has an unexpected structure or version and was not modified: {path}"
        )
    return data


def _find(data, entry_id):
    for e in data["entries"]:
        if e["entry_id"] == entry_id:
            return e
    raise EntryNotFoundError(f"No log entry with entry_id {entry_id!r}")


# ------------------------------------------------------------- public API

def load_log(path=None):
    """Return the whole log as a dict. A missing file gives an empty log
    (nothing is written). A corrupt file raises LogCorruptError."""
    with _lock:
        return copy.deepcopy(_load_unlocked(_resolve(path)))


def add_entry(entry, path=None):
    """Validate and append an entry. Returns the stored entry (with entry_id,
    created_at, updated_at). Rejects duplicate file_id and secret-named keys."""
    _validate_entry(entry)
    p = _resolve(path)
    with _lock:
        data = _load_unlocked(p)
        if any(e.get("file_id") == entry["file_id"] for e in data["entries"]):
            raise DuplicateFileIdError(f"An entry with file_id {entry['file_id']!r} already exists")
        now = _now_iso()
        stored = {
            "entry_id": str(uuid.uuid4()),
            "title": entry["title"].strip(),
            "local_file_name": entry["local_file_name"],
            "date": entry["date"],
            "file_size_bytes": entry["file_size_bytes"],
            "file_id": entry["file_id"],
            "video_id": entry.get("video_id"),
            "youtube_url": entry.get("youtube_url"),
            "manifest": copy.deepcopy(entry.get("manifest")),
            "metadata": copy.deepcopy(entry.get("metadata")),
            "local_policy": entry.get("local_policy", "keep"),
            "created_at": now,
            "updated_at": now,
        }
        data["entries"].append(stored)
        _atomic_write(p, data)
        return copy.deepcopy(stored)


def update_title(entry_id, new_title, path=None):
    """Change an entry's title and bump updated_at. Returns the updated entry.
    (Log only: pushing the title to YouTube is a later step.)"""
    _require_str("title", new_title)
    p = _resolve(path)
    with _lock:
        data = _load_unlocked(p)
        e = _find(data, entry_id)
        e["title"] = new_title.strip()
        e["updated_at"] = _now_iso(after=e.get("updated_at"))
        _atomic_write(p, data)
        return copy.deepcopy(e)


def update_policy(entry_id, local_policy, path=None):
    """Set what happens to the local files after upload. Returns the entry."""
    _validate_policy(local_policy)
    p = _resolve(path)
    with _lock:
        data = _load_unlocked(p)
        e = _find(data, entry_id)
        e["local_policy"] = local_policy
        e["updated_at"] = _now_iso(after=e.get("updated_at"))
        _atomic_write(p, data)
        return copy.deepcopy(e)


def list_entries(path=None):
    """Return all entries, oldest first."""
    with _lock:
        return copy.deepcopy(_load_unlocked(_resolve(path))["entries"])


def get_entry(entry_id, path=None):
    """Return one entry or raise EntryNotFoundError."""
    with _lock:
        return copy.deepcopy(_find(_load_unlocked(_resolve(path)), entry_id))


def set_video_id(entry_id, video_id, youtube_url, path=None):
    """Record the YouTube video ID and URL for an entry. Returns the entry."""
    _require_str("video_id", video_id)
    _require_str("youtube_url", youtube_url, allow_none=True)
    p = _resolve(path)
    with _lock:
        data = _load_unlocked(p)
        e = _find(data, entry_id)
        e["video_id"] = video_id.strip()
        e["youtube_url"] = youtube_url.strip() if youtube_url else None
        e["updated_at"] = _now_iso(after=e.get("updated_at"))
        _atomic_write(p, data)
        return copy.deepcopy(e)
