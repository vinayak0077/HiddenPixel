"""Video Vault - app.py

pywebview window that loads dashboard.html and exposes Api to the page.

    page  --(js_api)-->  Api.start_encode / start_decode / choose_* / save / delete ...
    Api   --thread-->    video_vault.pipeline.encode / decode
                         progress callback -> status.Status (status.json, atomic)
    page  <--poll--      Api.get_state()  (snapshot of the live Status + session info)

Rules kept here: the passphrase lives in memory only, for one job, and is wiped
afterwards; it never reaches status.json, logs, or the page's state. Only folders
this program created (inside a location the user picked) can ever be deleted.

Run:  python src\\app.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import webview

import config
import status as vv_status
import uploads_log

log = logging.getLogger("videovault.app")

APP_TITLE = "Video Vault"
MIN_FREE_BYTES = 2 * 1024 ** 3      # refuse locations with less than 2 GiB free
CONFIRM_WORD = "DELETE"
MAX_TITLE_LEN = 100
ENCODE_PREFIX = "VideoVault_"
DECODE_PREFIX = "Restored_"
UPLOAD_PREFIX = "vv_up_"            # temporary encode folders under work/
ENTRY_MARKER = ".vv_entry"          # inside such a folder: the id of its log entry
DESTINATIONS = ("save", "stage")
LOCAL_POLICIES = ("keep", "delete_after_upload")
DECODE_WORK_PREFIX = "vv_dec_"      # private folder pipeline.decode restores into
VIEWER_SWEEP_EVERY = 60
MEDIA_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".mp3", ".wav", ".m4a", ".flac")
TEXT_EXTS = (".md", ".txt", ".csv", ".json", ".log", ".py", ".html")
IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}
NEVER_OPEN_EXTS = (".py", ".html")  # opening these would run code
FILE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
URL_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VIDEO_TYPES = ("Video files (*.mkv;*.mp4;*.mov;*.webm)", "All files (*.*)")


# --------------------------------------------------------------------------
# Passphrase holder: memory only, wiped after the job.
# --------------------------------------------------------------------------
class _Secret:
    def __init__(self, text):
        self._buf = bytearray(text.encode("utf-8"))

    def get(self):
        return self._buf.decode("utf-8") if self._buf else ""

    def scrub(self, text):
        pw = self.get()
        return text.replace(pw, "***") if len(pw) >= 4 else text

    def clear(self):
        for i in range(len(self._buf)):
            self._buf[i] = 0
        self._buf = bytearray()


# --------------------------------------------------------------------------
# Path safety
# --------------------------------------------------------------------------
def _norm(p):
    return os.path.normcase(os.path.realpath(p))


def _is_within(child, parent):
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different drives
        return False


def _exact_blocked():
    home = Path.home()
    return {_norm(home), _norm(home.parent)}


def _tree_blocked():
    names = ["SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
             "ProgramW6432", "ProgramData"]
    out = {_norm(os.environ[n]) for n in names if os.environ.get(n)}
    for p in ("/bin", "/boot", "/dev", "/etc", "/proc", "/sbin", "/sys",
              "/usr", "/var", "/System", "/Library"):
        out.add(_norm(p))
    return out


def _is_protected(path):
    p = _norm(path)
    if os.path.dirname(p) == p:          # drive root such as C:\ or /
        return True
    if p in _exact_blocked():
        return True
    return any(_is_within(p, t) for t in _tree_blocked())


def _validate_location(path):
    """Error string, or None if the folder is acceptable."""
    if not path or not os.path.isdir(path):
        return "That folder does not exist."
    if _is_protected(path):
        return "Choose a normal folder, not a drive root, system folder or your home folder."
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError:
        return "That folder is not writable."
    if shutil.disk_usage(path).free < MIN_FREE_BYTES:
        return "Not enough free space (need at least %d GB)." % (MIN_FREE_BYTES // 1024 ** 3)
    return None


def _resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def _state_dir():
    """Where status.json lives (writable, outside the user's chosen location)."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    d = Path(base) / "VideoVault"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _work_dir():
    return str(Path(config.PROJECT_ROOT) / "work")


def _under_work(path):
    """True only if path really is inside PROJECT_ROOT/work (links resolved)."""
    root, real = _norm(_work_dir()), _norm(path)
    return real != root and _is_within(real, root)


def _decode_work_dir():
    return str(Path(config.VIEWER_DIR).parent)


def _inside_viewer(path):
    """True only for a real (not linked) path strictly inside VIEWER_DIR."""
    root, real = _norm(config.VIEWER_DIR), _norm(path)
    return real != root and _is_within(real, root) and not os.path.islink(path)


def _kind(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in MEDIA_EXTS:
        return "media"
    if ext in TEXT_EXTS:
        return "text"
    return "image" if ext in IMAGE_MIME else "other"


def _files_under(root):
    return [os.path.join(d, f) for d, _, names in os.walk(root) for f in names]


class _Refused(Exception):
    """A message that is safe to show on the page."""


def _dialog_type(name):
    """pywebview >= 5 has webview.FileDialog.X, older versions webview.X_DIALOG."""
    fd = getattr(webview, "FileDialog", None)
    if fd is not None:
        return getattr(fd, name)
    return getattr(webview, {"OPEN": "OPEN_DIALOG", "FOLDER": "FOLDER_DIALOG"}[name])


# --------------------------------------------------------------------------
# pipeline progress(stage, done, total)  ->  Status tasks
#
# Stage names come from pack / encode_video / decode_video / pipeline. They are
# matched by keyword; an unmatched stage is logged once ("unmapped progress stage")
# and ignored, so the fix is a one-line edit to the tables below.
# Reaching a later task marks every earlier one complete.
# --------------------------------------------------------------------------
_ENCODE_HINTS = (("pack", "compression"), ("render", "rendering"), ("ffmpeg", "ffmpeg_encoding"),
                 ("encod", "ffmpeg_encoding"), ("master", "ffmpeg_encoding"),
                 ("upload", "ffmpeg_encoding"), ("manifest", "manifest"),
                 ("finalizing", "ffmpeg_encoding"), ("done", "manifest"))
_DECODE_HINTS = (("download", "download"), ("manifest", "read_manifest"), ("read", "read_frames"), ("frame", "read_frames"),
                 ("sampl", "sample_rs_decode"), ("reed", "sample_rs_decode"),
                 ("rs_", "sample_rs_decode"), ("rs-", "sample_rs_decode"),
                 ("parity", "parity_recovery"), ("recover", "parity_recovery"),
                 ("reassembl", "reassemble"), ("unpack", "decrypt"), ("decrypt", "decrypt"),
                 ("decompress", "decompress"), ("verif", "verify"),
                 ("sav", "save"), ("done", "save"))
_UNITS = {"download": "bytes", "compression": "bytes", "rendering": "frames", "ffmpeg_encoding": "frames",
          "read_frames": "frames", "sample_rs_decode": "frames"}


def _ytdlp_cmd(exe, video_id, dl_dir):
    """yt-dlp command line. Only the 11-character video ID ever reaches it (never the pasted
    text), the URL is rebuilt here, and '--' stops it being read as an option."""
    return [exe, "--ignore-config", "--no-playlist", "--newline", "--no-colors",
            "-f", "bestvideo/best",
            "--progress-template",
            "download:vv:%(progress.downloaded_bytes)s:%(progress.total_bytes)s"
            ":%(progress.total_bytes_estimate)s",
            "-o", os.path.join(dl_dir, "video.%(ext)s"),
            "--", "https://www.youtube.com/watch?v=" + video_id]


def _parse_progress(line):
    """'vv:<done>:<total>:<estimate>' -> (done, total) or None. 'NA' parts are ignored."""
    if not line.startswith("vv:"):
        return None
    nums = []
    for part in line.strip().split(":")[1:4]:
        try:
            nums.append(int(float(part)))
        except ValueError:
            nums.append(None)
    nums += [None] * (3 - len(nums))
    done, total, est = nums
    if done is None or done < 0:
        return None
    return done, (total or est)


def _youtube_id(text):
    """11-character video ID from a youtube.com/watch?v= link, a youtu.be/ link or a bare ID."""
    if not isinstance(text, str):
        return None
    t = text.strip().strip('"')
    if VIDEO_ID_RE.fullmatch(t):
        return t
    try:
        u = urlparse(t if "//" in t else "https://" + t)
        host = (u.hostname or "").lower()
        if host in ("youtu.be", "www.youtu.be"):
            cand = u.path.strip("/").split("/")[0]
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com") and u.path.rstrip("/") == "/watch":
            cand = (parse_qs(u.query).get("v") or [""])[0]
        else:
            return None
    except ValueError:
        return None
    return cand if VIDEO_ID_RE.fullmatch(cand) else None


def _log_path():
    return config.UPLOADS_LOG_PATH


def _log_error(exc):
    """Page-safe error for the upload log: log errors are readable, anything else is just its type."""
    if isinstance(exc, uploads_log.LogError):
        return {"ok": False, "error": str(exc)}
    if isinstance(exc, AttributeError) and "UPLOADS_LOG_PATH" in str(exc):
        return {"ok": False, "error": "UPLOADS_LOG_PATH is missing from config.py."}
    return {"ok": False, "error": "Upload log error: %s" % type(exc).__name__}


class _Progress:
    def __init__(self, st, mode):
        self.st = st
        self.keys = st.task_keys
        self.hints = _ENCODE_HINTS if mode == "encode" else _DECODE_HINTS
        self.idx = -1
        self._unknown = set()

    @property
    def current_key(self):
        return self.keys[max(self.idx, 0)]

    def __call__(self, stage, done, total):
        try:                                  # progress must never break the pipeline
            s = str(stage).lower()
            key = next((k for needle, k in self.hints if needle in s and k in self.keys), None)
            if key is None:
                if s not in self._unknown:
                    self._unknown.add(s)
                    log.warning("unmapped progress stage %r", stage)
                return
            i = self.keys.index(key)
            for j in range(self.idx + 1, i):
                self.st.complete(self.keys[j])
            self.idx = max(self.idx, i)
            self.st.update(key, done=done, total=total, unit=_UNITS.get(key, ""))
        except Exception:  # noqa: BLE001
            log.debug("progress update skipped", exc_info=True)

    def complete_all(self):
        for k in self.keys:
            self.st.complete(k)


# --------------------------------------------------------------------------
class Api:
    """Public methods are callable from the page. Private state starts with '_'."""

    def __init__(self):
        self._window = None
        self._location = None
        self._roots = set()        # validated locations used this session
        self._created = []         # folders this program created
        self._status = None
        self._outputs = None
        self._job_lock = threading.Lock()
        self._busy = False
        self._handoff = None       # thread allowed to pass its job lock to the upload
        self._state_dir = _state_dir()
        self._viewer_lock = threading.RLock()
        self.viewer_sweep()                                   # startup
        threading.Thread(target=self._viewer_timer, daemon=True, name="viewer-sweep").start()

    def _set_window(self, window):
        self._window = window

    # ---- job plumbing ----------------------------------------------------
    def _begin(self):
        with self._job_lock:
            if self._handoff == threading.get_ident():
                self._handoff = None
                return True
            if self._busy:
                return False
            self._busy = True
            return True

    def _end(self):
        with self._job_lock:
            self._busy = False

    def _launch(self, kind, prefix, secret, args):
        """Create the output folder and Status, then run the job in a thread."""
        task_id = uuid.uuid4().hex[:8]
        out_dir = None
        try:
            if kind == "decode":
                # Private staging: files move on only after the SHA-256 check passed.
                out_dir = os.path.join(_decode_work_dir(), DECODE_WORK_PREFIX + task_id)
                os.makedirs(out_dir)
            elif args.get("destination") == "stage":
                # Temporary name: the file ID is only known after encoding.
                # Not added to _created: only the upload may delete this folder.
                out_dir = os.path.join(_work_dir(), UPLOAD_PREFIX + task_id)
                os.makedirs(out_dir)
            else:
                out_dir = os.path.join(self._location, "%s%s" % (prefix, task_id))
                os.makedirs(out_dir)
                self._roots.add(_norm(self._location))
                self._created.append(out_dir)      # recorded before any work starts
            dl = kind == "decode" and args.get("source", {}).get("type") == "video_id"
            st = vv_status.Status(str(self._state_dir / "status.json"), kind,
                                  upload=False, download=dl)
            st.add_redaction(secret.get())
            self._status, self._outputs = st, None
        except Exception as exc:  # noqa: BLE001
            secret.clear()
            self._end()
            return {"ok": False, "error": "Could not start: %s" % type(exc).__name__}
        threading.Thread(target=self._run_job, args=(kind, st, secret, out_dir, args),
                         daemon=True, name="job-" + task_id).start()
        return {"ok": True, "task_id": task_id}

    def _run_job(self, kind, st, secret, out_dir, args):
        prog = _Progress(st, kind)
        try:
            from video_vault import pipeline      # late: the window opens even if it breaks
            if kind == "encode":
                res = pipeline.encode(args["inputs"], out_dir, secret.get(),
                                      compress=args["compress"], upload_mode="manual",
                                      progress=prog)
                prog.complete_all()
                destination = args.get("destination", "save")
                if destination == "stage":
                    file_id = getattr(res, "file_id", None)
                    if not file_id:
                        with open(res.manifest_path, "r", encoding="utf-8") as f:
                            file_id = json.load(f).get("file_id")
                    if not isinstance(file_id, str) or not FILE_ID_RE.fullmatch(file_id):
                        raise ValueError("encode result has no usable file ID; files kept in " + out_dir)
                    final = os.path.join(_work_dir(), file_id)
                    if os.path.lexists(final):
                        raise FileExistsError("%s already exists; new files kept in %s"
                                              % (final, out_dir))
                    os.rename(out_dir, final)
                    moved = {n: os.path.join(final, Path(getattr(res, n)).name)
                             for n in ("master_path", "upload_path", "manifest_path")}
                    res = SimpleNamespace(frame_count=res.frame_count, file_id=file_id, **moved)
                    out_dir = final
                self._outputs = {"dir": out_dir, "warnings": [],
                                 "files": [Path(res.master_path).name, Path(res.upload_path).name,
                                           Path(res.manifest_path).name]}
                st.finish(True, "Encoded %d frames. Master video, upload copy and manifest saved."
                          % res.frame_count)
                policy = "delete_after_upload" if destination == "stage" else "keep"
                self._log_encode(st, secret, res, args["inputs"], policy)   # after status is done
            else:
                src = args["source"]
                dl_dir = None
                try:                               # out_dir is private staging, always removed
                    try:
                        if src["type"] == "video_id":
                            dl_dir = tempfile.mkdtemp(prefix="vv_dl_", dir=_decode_work_dir())
                            video = self._download(src["value"], dl_dir, st)
                        else:
                            video = src["value"]
                        res = pipeline.decode(video, out_dir, secret.get(), progress=prog)
                    finally:
                        if dl_dir:                 # the download is large; never keep it
                            shutil.rmtree(dl_dir, ignore_errors=True)
                    if res.missing_chunks:
                        st.set_missing_chunks(res.missing_chunks)
                    self._outputs = {"dir": None, "files": [], "warnings": list(res.warnings)}
                    if res.ok:                     # pipeline.decode verified the SHA-256
                        try:
                            folder, files, message = self._place_restored(
                                out_dir, getattr(res, "file_id", None), args.get("save_folder"))
                        except _Refused as exc:
                            st.fail(prog.current_key, str(exc))
                        else:
                            prog.complete_all()
                            self._outputs.update(dir=folder, files=files)
                            st.finish(True, message, verified=True)
                    else:
                        st.fail(prog.current_key, secret.scrub(res.message) or "Failed")
                finally:
                    shutil.rmtree(out_dir, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001 - every failure goes to the page
            msg = secret.scrub("%s: %s" % (type(exc).__name__, exc))[:300]
            log.error("%s job failed: %s", kind, type(exc).__name__)
            try:
                st.fail(prog.current_key, msg)
            except Exception:  # noqa: BLE001
                log.error("could not record failure")
            if kind == "decode":
                self._drop_if_empty(out_dir)
        finally:
            try:
                st.flush()
            except Exception:  # noqa: BLE001
                pass
            secret.clear()
            self._end()

    def _upload_after_encode(self, entry, out_dir, args):
        """Start the same background upload as start_upload. Returns True if start_upload
        took over the job lock (so _run_job must not release it)."""
        def fail(msg):
            with self._up_lock:
                self._up.update(state="failed", error="%s Files kept in %s" % (msg, out_dir))

        entry_id = (entry or {}).get("id") or (entry or {}).get("entry_id")
        if not entry_id:
            why = " ".join((self._outputs or {}).get("warnings") or [])
            fail(("Not uploaded: the upload log was not updated. " + why).strip())
            return False
        if args["destination"] == "upload":
            try:
                Path(out_dir, ENTRY_MARKER).write_text(entry_id, encoding="utf-8")
            except OSError:
                fail("Not uploaded: could not write to the work folder.")
                return False
        self._handoff = threading.get_ident()
        res = self.start_upload(entry_id, entry.get("title"), args["privacy"],
                                args["account_label"])
        handed_off = self._handoff is None
        self._handoff = None
        if not res.get("ok"):
            fail(res.get("error") or "Upload did not start.")
        return handed_off

    def _delete_work_copy(self, entry_id, upload_path):
        """Call only after set_video_id succeeded. Returns a warning string or None."""
        folder = os.path.dirname(upload_path)
        try:
            entry = uploads_log.get_entry(entry_id, path=_log_path()) or {}
            if entry.get("local_policy") != "delete_after_upload":
                return None
            name = os.path.basename(folder)
            if (os.path.islink(folder)
                    or os.path.dirname(_norm(folder)) != _norm(_work_dir())
                    or _norm(folder) == _norm(config.VIEWER_DIR)
                    or not (name == entry.get("file_id") or name.startswith(UPLOAD_PREFIX))
                    or not all(_under_work(p) for p in _files_under(folder))):
                return None                       # not a staged copy: never touched
            shutil.rmtree(folder)
        except Exception as exc:  # noqa: BLE001 - the upload itself succeeded
            return "Uploaded, but could not delete the local files (%s). Check %s" % (
                type(exc).__name__, folder)
        return None

    def _place_restored(self, staging, file_id, save_folder):
        """Move verified files to the viewer (small) or to save_folder (large)."""
        names = [os.path.relpath(p, staging) for p in _files_under(staging)]
        total = sum(os.path.getsize(os.path.join(staging, n)) for n in names)
        in_app = total < config.VIEWER_IN_APP_MAX_BYTES
        task_id = os.path.basename(staging)[len(DECODE_WORK_PREFIX):]
        if in_app:
            base = str(config.VIEWER_DIR)
            group = file_id if isinstance(file_id, str) and FILE_ID_RE.fullmatch(file_id) else task_id
            if os.path.lexists(os.path.join(base, group)):
                group = "%s_%s" % (group, task_id)
            dest = os.path.join(base, group)
        else:
            if not save_folder:
                raise _Refused("The restored data is %d MB, too large for the in-app viewer. Nothing "
                               "was saved. Decode again with a save folder." % (total // 1024 ** 2))
            if shutil.disk_usage(save_folder).free <= total:
                raise _Refused("Not enough free space in the save folder.")
            group = DECODE_PREFIX + task_id
            dest = os.path.join(save_folder, group)
        with self._viewer_lock:
            os.makedirs(dest)
            try:
                if not in_app:
                    self._roots.add(_norm(save_folder))
                    self._created.append(dest)
                for child in os.listdir(staging):
                    shutil.move(os.path.join(staging, child), os.path.join(dest, child))
                items = self._viewer_load()
                for name in names:
                    path = os.path.abspath(os.path.join(dest, name))
                    item_id = hashlib.sha256(os.path.normcase(path).encode("utf-8")).hexdigest()
                    items[item_id] = {"name": name.replace(os.sep, "/"), "path": path, "group": group,
                                      "location": "app" if in_app else "saved",
                                      "last_access": time.time()}
                self._viewer_store(items)
            except Exception:
                shutil.rmtree(dest, ignore_errors=True)   # a folder made just above
                raise
        where = "Open them from the in-app viewer." if in_app else "Saved in " + dest
        return dest, [n.replace(os.sep, "/") for n in names], \
            "Restored %d file(s), SHA-256 verified. %s" % (len(names), where)

    @staticmethod
    def _encode_result_dict(res, inputs):
        """Encode result (object or dict) -> the dict log_encode_result expects."""
        get = (lambda k: res.get(k)) if isinstance(res, dict) else (lambda k: getattr(res, k, None))
        # Whitelist only: nothing else is ever copied, so the passphrase cannot end up here.
        d = {k: get(k) for k in ("file_id", "file_size_bytes", "manifest", "metadata")}
        mpath = get("manifest_path")

        upload = get("upload_path")
        if not upload:
            upload = next((f for f in (get("files") or [])
                            if str(f).lower().endswith(".upload.mp4")), None)
        if not upload:
            if isinstance(res, dict):
                present = sorted(map(str, res))
            else:
                present = sorted(n for n in dir(res)
                                    if not n.startswith("_") and not callable(getattr(res, n, None)))
            raise ValueError("encode result has no upload_path and no '.upload.mp4' entry in "
                                "files; fields present: %s" % present)
        upload = str(upload)                      # a Path becomes the str that log_encode_result requires
        if not os.path.isabs(upload) and mpath:   # a bare file name is resolved next to the manifest
            upload = os.path.join(os.path.dirname(str(mpath)), upload)
        d["upload_path"] = upload

        def _load(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

        try:
            d["file_size_bytes"] = os.path.getsize(upload)
        except OSError as exc:
            raise OSError("cannot read the upload file: %s" % upload) from exc
        if d["manifest"] is None and mpath and os.path.isfile(mpath):
            d["manifest"] = _load(mpath)
        if d["metadata"] is None and mpath:
            meta = Path(mpath).with_name("metadata.json")
            if meta.is_file():
                d["metadata"] = _load(meta)
        if d["file_id"] is None and isinstance(d["manifest"], dict):
            d["file_id"] = d["manifest"].get("file_id")
        d["inputs"] = list(inputs)
        return d

    def _log_encode(self, st, secret, res, inputs, local_policy="keep"):
        """Add a finished encode to the upload log and read it back. A failure is reported in
        the status file and the outputs warnings; it never undoes the encode."""
        try:
            result = self._encode_result_dict(res, inputs)
            result["local_policy"] = local_policy
            logged = self.log_encode_result(result)
            if logged.get("ok"):
                entry = logged.get("entry")
                entry_id = ((entry.get("id") or entry.get("entry_id"))
                            if isinstance(entry, dict) else entry)
                saved = (uploads_log.get_entry(entry_id, path=_log_path())
                         if isinstance(entry_id, str) else None)
                if saved:
                    return saved
                problem = "add_entry ran, but the entry could not be read back"
            else:
                problem = logged.get("error") or "unknown error"
        except Exception as exc:  # noqa: BLE001
            log.exception("could not log the encode result")
            problem = "%s: %s" % (type(exc).__name__, exc)
        problem = secret.scrub(str(problem))[:300]
        log.error("upload log not updated: %s", problem)
        try:
            if self._outputs is not None:
                self._outputs["warnings"].append("Upload log not updated: " + problem)
            prev = (st.snapshot().get("result") or {}).get("message", "")
            st.finish(True, (prev + " Upload log not updated: " + problem).strip())
        except Exception:  # noqa: BLE001
            log.error("could not record upload log failure")

    def _download(self, video_id, dl_dir, st):
        """Download the video with yt-dlp into dl_dir and return the file path."""
        import pack as pack_mod                  # same tool lookup as ffmpeg / age / zstd
        try:
            exe = pack_mod.find_tool("yt-dlp")
        except Exception:  # noqa: BLE001
            raise RuntimeError("yt-dlp not found. Run: pip install yt-dlp "
                               "(or put yt-dlp.exe in the bin folder).") from None
        st.start("download")
        tail = deque(maxlen=6)
        proc = subprocess.Popen(_ytdlp_cmd(exe, video_id, dl_dir), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", creationflags=_NO_WINDOW)
        try:
            for line in proc.stdout:
                got = _parse_progress(line)
                if got:
                    st.update("download", done=got[0], total=got[1], unit="bytes")
                elif line.strip():
                    tail.append(line.strip())
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
        if rc != 0:
            raise RuntimeError("Download failed: " + " | ".join(tail)[-200:])
        files = [f for f in Path(dl_dir).iterdir()
                 if f.is_file() and f.name.startswith("video.")
                 and not f.name.endswith((".part", ".ytdl"))]
        if not files:
            raise RuntimeError("Download finished but no video file was found.")
        st.complete("download")
        return str(max(files, key=lambda f: f.stat().st_size))

    def _drop_if_empty(self, path):
        """A failed decode must not leave an empty Restored_* folder behind."""
        try:
            os.rmdir(path)
            self._created = [p for p in self._created if p != path]
        except OSError:
            pass

    # ---- page-facing: state & dialogs ---------------------------------------
    def get_state(self):
        """Read-only snapshot for the page to poll. Contains no secrets."""
        try:
            st = self._status
            return {"ok": True, "busy": self._busy, "location": self._location,
                    "snapshot": st.snapshot() if st else None,
                    "outputs": self._outputs, "created": list(self._created)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    def _pick(self, kind, **kw):
        picked = self._window.create_file_dialog(_dialog_type(kind), **kw)
        if not picked:
            return []
        return list(picked) if isinstance(picked, (list, tuple)) else [picked]

    def choose_location(self):
        if self._busy:
            return {"ok": False, "error": "A job is running."}
        picked = self._pick("FOLDER")
        if not picked:
            return {"ok": False, "cancelled": True}
        err = _validate_location(picked[0])
        if err:
            return {"ok": False, "error": err}
        self._location = os.path.abspath(picked[0])
        return {"ok": True, "location": self._location}

    def choose_input_files(self):
        picked = self._pick("OPEN", allow_multiple=True)
        return {"ok": True, "paths": [os.path.abspath(p) for p in picked]} if picked \
            else {"ok": False, "cancelled": True}

    def choose_input_folder(self):
        picked = self._pick("FOLDER")
        return {"ok": True, "paths": [os.path.abspath(picked[0])]} if picked \
            else {"ok": False, "cancelled": True}

    def choose_video(self):
        picked = self._pick("OPEN", file_types=VIDEO_TYPES)
        return {"ok": True, "path": os.path.abspath(picked[0])} if picked \
            else {"ok": False, "cancelled": True}

    # ---- page-facing: jobs --------------------------------------------------
    def start_encode(self, inputs, passphrase, upload_mode="A", compress=True,
                     destination="save", privacy="unlisted", account_label=""):
        if destination in ("upload", "both"):
            return {"ok": False, "error": "Upload from the Upload tab."}
        if destination not in DESTINATIONS:
            return {"ok": False, "error": "Destination must be save or stage."}
        if destination == "save" and not self._location:
            return {"ok": False, "error": "Choose a location first."}
        if not isinstance(inputs, (list, tuple)) or not inputs:
            return {"ok": False, "error": "Add at least one file, folder or zip."}
        paths = [os.path.abspath(str(p)) for p in inputs]
        missing = [p for p in paths if not os.path.exists(p)]
        if missing:
            return {"ok": False, "error": "Not found: %s" % missing[0]}
        if not isinstance(passphrase, str) or not passphrase:
            return {"ok": False, "error": "Enter a passphrase."}
        if upload_mode != "A":
            return {"ok": False, "error": "Only mode A (save files for manual upload) is available yet."}
        if destination == "stage":
            try:
                os.makedirs(_work_dir(), exist_ok=True)
                err = _validate_location(_work_dir())
            except OSError:
                err = "The work folder is not writable."
        else:
            err = _validate_location(self._location)
        if err:
            return {"ok": False, "error": err}
        if not self._begin():
            return {"ok": False, "error": "A job is already running."}
        secret = _Secret(passphrase)
        passphrase = None
        return self._launch("encode", ENCODE_PREFIX, secret,
                            {"inputs": paths, "compress": bool(compress),
                             "destination": destination})

    def start_decode(self, source, passphrase, save_folder=None):
        """source: a video file path, a YouTube link, or an 11-character video ID.
        save_folder is used only when the restored data is too large for the viewer."""
        src = (source or "").strip().strip('"')
        if os.path.isfile(src):
            src_info = {"type": "file", "value": os.path.abspath(src)}
        else:
            m = URL_ID_RE.search(src)
            vid = m.group(1) if m else (src if VIDEO_ID_RE.match(src) else None)
            if not vid:
                return {"ok": False, "error": "Paste a YouTube link or video ID, or choose a video file."}
            src_info = {"type": "video_id", "value": vid}
        if not isinstance(passphrase, str) or not passphrase:
            return {"ok": False, "error": "Enter a passphrase."}
        try:
            if save_folder:
                err = _validate_location(save_folder)
                if not err and _is_within(_norm(save_folder), _norm(_decode_work_dir())):
                    err = "Choose a save folder outside the app's work folder."
                if err:
                    return {"ok": False, "error": err}
                save_folder = os.path.abspath(save_folder)
            os.makedirs(_decode_work_dir(), exist_ok=True)
            err = _validate_location(_decode_work_dir())
        except (OSError, TypeError, ValueError):
            err = "That folder cannot be used."
        if err:
            return {"ok": False, "error": err}
        if not self._begin():
            return {"ok": False, "error": "A job is already running."}
        secret = _Secret(passphrase)
        passphrase = None
        return self._launch("decode", DECODE_PREFIX, secret,
                            {"source": src_info, "save_folder": save_folder})

    # ---- page-facing: session actions -----------------------------------------
    def save(self):
        if self._busy:
            return {"ok": False, "error": "A job is still running."}
        return {"ok": True, "kept": [p for p in self._created if os.path.lexists(p)]}

    def save_and_exit(self):
        result = self.save()
        if result.get("ok"):
            self._window.destroy()
        return result

    def _is_ours(self, p):
        """Only folders this program made: a direct child of a validated location, with our prefix."""
        return (p in self._created and os.path.isabs(p)
                and _norm(os.path.dirname(p)) in self._roots
                and os.path.basename(p).startswith((ENCODE_PREFIX, DECODE_PREFIX)))

    def delete_and_exit(self, confirm_text):
        if confirm_text != CONFIRM_WORD:
            return {"ok": False, "error": "Type %s exactly to confirm." % CONFIRM_WORD}
        if self._busy:
            return {"ok": False, "error": "A job is still running."}
        report = []
        for p in sorted(set(self._created), key=len, reverse=True):
            item = {"path": p}
            try:
                if not self._is_ours(p):
                    item["result"] = "skipped: not created by this program"
                elif _is_protected(p):
                    item["result"] = "skipped: protected location"
                elif not os.path.lexists(p):
                    item["result"] = "already gone"
                elif os.path.islink(p) or os.path.isfile(p):
                    os.remove(p)
                    item["result"] = "deleted"
                elif os.path.isdir(p):
                    shutil.rmtree(p)
                    item["result"] = "deleted"
                else:
                    item["result"] = "skipped: unknown type"
            except OSError as exc:
                item["result"] = "error: %s" % type(exc).__name__
            report.append(item)
        failed = [r for r in report if r["result"].startswith(("error", "skipped"))]
        if not failed:
            self._window.destroy()
        return {"ok": not failed, "report": report,
                "error": "Some items were not deleted." if failed else None}

    # ---- page-facing: upload log ----------------------------------------------
    def log_encode_result(self, result):
        """Add one entry to the upload log for a finished encode. Never stores the passphrase:
        only the whitelisted keys below are read from `result`."""
        try:
            if not isinstance(result, dict):
                return {"ok": False, "error": "result must be a dict."}
            upload_path = result.get("upload_path")
            if not isinstance(upload_path, str) or not upload_path.strip():
                return {"ok": False, "error": "result has no upload_path."}
            now = datetime.now(timezone.utc)
            names = [os.path.basename(str(p).rstrip("\\/")) for p in (result.get("inputs") or [])]
            names = [n for n in names if n]
            if len(names) == 1:
                title = names[0][:MAX_TITLE_LEN]
            else:
                title = "Vault - %s - %s" % ((names[0] if names else "files")[:60], now.strftime("%Y-%m-%d"))
            entry = {"title": title,
                     "local_file_name": os.path.basename(upload_path),
                     "date": now.isoformat(),
                     "file_size_bytes": result.get("file_size_bytes"),
                     "file_id": result.get("file_id"),
                     "manifest": result.get("manifest"),
                     "metadata": result.get("metadata"),
                     "local_policy": (result.get("local_policy")
                                      if result.get("local_policy") in LOCAL_POLICIES else "keep")}
            return {"ok": True, "entry": uploads_log.add_entry(entry, path=_log_path())}
        except Exception as exc:  # noqa: BLE001
            log.exception("add_entry failed")
            return _log_error(exc)

    def list_upload_log(self):
        try:
            return {"ok": True, "entries": list(reversed(uploads_log.list_entries(path=_log_path())))}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)

    def rename_upload(self, entry_id, new_title):
        try:
            if not isinstance(entry_id, str) or not entry_id.strip():
                return {"ok": False, "error": "Missing entry id."}
            if not isinstance(new_title, str) or not new_title.strip():
                return {"ok": False, "error": "Title cannot be empty."}
            title = new_title.strip()
            if len(title) > MAX_TITLE_LEN:
                return {"ok": False, "error": "Title is too long (max %d characters)." % MAX_TITLE_LEN}
            return {"ok": True, "entry": uploads_log.update_title(entry_id, title, path=_log_path())}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)

    def record_manual_link(self, entry_id, youtube_url_or_id):
        try:
            if not isinstance(entry_id, str) or not entry_id.strip():
                return {"ok": False, "error": "Missing entry id."}
            vid = _youtube_id(youtube_url_or_id)
            if not vid:
                return {"ok": False, "error": "Paste a youtube.com/watch?v= link, a youtu.be/ link "
                                              "or the 11-character video ID."}
            url = "https://www.youtube.com/watch?v=" + vid
            return {"ok": True, "entry": uploads_log.set_video_id(entry_id, vid, url, path=_log_path())}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)

    # ---- page-facing: YouTube (Option B) --------------------------------------
    def connect_account(self, account_label):
        try:
            import youtube_auth                    # late: Option A works without Google libraries
            youtube_auth.authorize_new_account(account_label.strip(),
                                               os.environ["VV_CLIENT_SECRET"])
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            log.error("connect account failed: %s", type(exc).__name__)
            return {"ok": False}

    def start_youtube_upload(self, entry_id, account_label, title):
        """Blocks until the upload ends. Holds the job lock, so the file cannot be deleted."""
        if not self._begin():
            return {"ok": False, "error": "A job is already running."}
        try:
            import youtube_auth
            import youtube_upload
            entry = next((e for e in uploads_log.list_entries(path=_log_path())
                          if isinstance(entry_id, str)
                          and entry_id in (e.get("id"), e.get("entry_id"))), None)
            if entry is None:
                return {"ok": False, "error": "No such log entry."}
            if entry.get("video_id"):
                return {"ok": False, "error": "This entry already has a video ID."}
            # The log keeps only the file name, so look in this program's encode folders.
            name = os.path.basename(entry.get("local_file_name") or "")
            folders = [Path(p) for p in self._created]
            if self._location:
                folders += Path(self._location).glob(ENCODE_PREFIX + "*")
            size = entry.get("file_size_bytes")
            upload_path = next((str(f / name) for f in folders
                                if name.endswith(".upload.mp4") and (f / name).is_file()
                                and size in (None, (f / name).stat().st_size)), None)
            if upload_path is None:
                return {"ok": False, "error": "Upload file not found. Choose the location "
                                              "where it was encoded."}
            try:
                video_id = youtube_upload.upload_private(upload_path, title, "", account_label)
            except (youtube_auth.AuthNeeded, youtube_upload.QuotaExceeded,
                    youtube_upload.UploadError) as exc:
                return {"ok": False, "error": str(exc)}
            url = "https://www.youtube.com/watch?v=" + video_id
            try:
                uploads_log.set_video_id(entry_id, video_id, url, path=_log_path())
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": "Uploaded, but the log was not updated. "
                                              "Record this link by hand: " + url}
            return {"ok": True, "video_id": video_id, "url": url}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)
        finally:
            self._end()

    # ---- page-facing: upload system, Part A -------------------------------------
    _UP_PRIVACY = ("unlisted", "private", "public")
    _up_lock = threading.Lock()
    _up = {"state": "idle", "bytes_sent": 0, "total_bytes": 0,
           "video_id": None, "url": None, "error": None, "warning": None}

    def _find_upload_file(self, entry):
        """The log keeps only the file name, so look in this program's encode folders."""
        name = os.path.basename(entry.get("local_file_name") or "")
        if not name.endswith(".upload.mp4"):
            return None
        file_id = entry.get("file_id")
        if isinstance(file_id, str) and FILE_ID_RE.fullmatch(file_id):   # "stage"
            staged = Path(_work_dir()) / file_id / name
            if staged.is_file():
                return str(staged)
        entry_id = entry.get("id") or entry.get("entry_id")
        for folder in Path(_work_dir()).glob(UPLOAD_PREFIX + "*"):   # older "upload only" runs
            try:
                if ((folder / ENTRY_MARKER).read_text(encoding="utf-8") == entry_id
                        and (folder / name).is_file()):
                    return str(folder / name)
            except OSError:
                pass
        folders = [Path(p) for p in self._created]
        if self._location:
            folders += Path(self._location).glob(ENCODE_PREFIX + "*")
        size = entry.get("file_size_bytes")
        return next((str(f / name) for f in folders
                     if (f / name).is_file()
                     and size in (None, (f / name).stat().st_size)), None)

    def list_uploadable(self):
        try:
            out = []
            for e in reversed(uploads_log.list_entries(path=_log_path())):
                if e.get("video_id"):
                    continue
                path = self._find_upload_file(e)
                if path is None:
                    continue
                out.append({"entry_id": e.get("id") or e.get("entry_id"),
                            "title": e.get("title"),
                            "local_file_name": e.get("local_file_name"),
                            "file_size_bytes": e.get("file_size_bytes"),
                            "date": e.get("date"),
                            "local_policy": e.get("local_policy", "keep"),
                            "in_work": _under_work(path)})
            return {"ok": True, "entries": out}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)

    def start_upload(self, entry_id, log_title, privacy="unlisted", account_label="",
                     delete_local=None):
        reserved = False
        try:
            if not isinstance(entry_id, str) or not entry_id.strip():
                return {"ok": False, "error": "Missing entry id."}
            entry = uploads_log.get_entry(entry_id, path=_log_path())
            if not entry:
                return {"ok": False, "error": "No such log entry."}
            if entry.get("video_id"):
                return {"ok": False, "error": "This vault is already uploaded."}
            if not isinstance(log_title, str) or not log_title.strip():
                return {"ok": False, "error": "Title cannot be empty."}
            log_title = log_title.strip()
            if len(log_title) > MAX_TITLE_LEN:
                return {"ok": False, "error": "Title is too long (max %d characters)." % MAX_TITLE_LEN}
            if privacy is None:
                privacy = "unlisted"
            if privacy not in self._UP_PRIVACY:
                return {"ok": False, "error": "Privacy must be unlisted, private or public."}
            if not isinstance(account_label, str) or not account_label.strip():
                return {"ok": False, "error": "Choose a YouTube account."}
            account_label = account_label.strip()
            if delete_local is not None and not isinstance(delete_local, bool):
                return {"ok": False, "error": "delete_local must be true or false."}
            file_id = entry.get("file_id")
            if not isinstance(file_id, str) or not file_id.strip():
                return {"ok": False, "error": "This log entry has no file ID."}
            upload_path = self._find_upload_file(entry)
            if upload_path is None:
                return {"ok": False, "error": "Upload file not found. Choose the location "
                                              "where it was encoded."}
            import youtube_auth
            try:
                youtube_auth.get_credentials(account_label)
            except youtube_auth.AuthNeeded as exc:
                return {"ok": False, "error": str(exc)}

            suffix = " \u00b7 " + file_id[:8]
            yt_title = log_title[:MAX_TITLE_LEN - len(suffix)].rstrip() + suffix
            description = "Video Vault archive. ID %s." % file_id

            with self._up_lock:
                if self._up["state"] == "uploading":
                    return {"ok": False, "error": "An upload is already running."}
                if not self._begin():            # also blocks encode/delete during the upload
                    return {"ok": False, "error": "A job is already running."}
                reserved = True
                self._up.update(state="uploading", bytes_sent=0,
                                total_bytes=os.path.getsize(upload_path),
                                video_id=None, url=None, error=None, warning=None)
            try:
                uploads_log.update_title(entry_id, log_title, path=_log_path())
                if delete_local is not None:      # None: keep the entry's own policy
                    uploads_log.update_policy(
                        entry_id, "delete_after_upload" if delete_local else "keep",
                        path=_log_path())
            except Exception:
                with self._up_lock:
                    self._up["state"] = "idle"
                raise
            threading.Thread(target=self._upload_worker, daemon=True,
                             args=(entry_id, upload_path, yt_title, description,
                                   account_label, privacy)).start()
            reserved = False                      # the worker now owns the job lock
            return {"ok": True, "started": True}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)
        finally:
            if reserved:
                self._end()

    def _upload_worker(self, entry_id, upload_path, yt_title, description,
                       account_label, privacy):
        video_id = url = None

        def fail(msg):
            with self._up_lock:
                self._up.update(state="failed", error=msg)

        def done(warning):
            with self._up_lock:
                self._up.update(state="done", video_id=video_id, url=url, error=None,
                                warning=warning)

        def progress(sent, total):
            with self._up_lock:
                self._up.update(bytes_sent=int(sent), total_bytes=int(total))

        try:
            import youtube_auth
            import youtube_upload
            try:
                video_id = youtube_upload.upload_private(
                    upload_path, yt_title, description, account_label,
                    progress=progress, privacy=privacy)
            except (youtube_auth.AuthNeeded, youtube_upload.QuotaExceeded,
                    youtube_upload.UploadError) as exc:
                fail(str(exc))                    # quota errors are never retried
                return
            url = "https://www.youtube.com/watch?v=" + video_id
            try:
                uploads_log.set_video_id(entry_id, video_id, url, path=_log_path())
            except Exception:  # noqa: BLE001
                log.exception("set_video_id failed")
                done("Uploaded, but the log needs a manual link. Paste this into Save link: "
                     "%s Local files were kept." % url)
                return
            done(self._delete_work_copy(entry_id, upload_path))
        except Exception as exc:  # noqa: BLE001
            log.error("upload failed: %s", type(exc).__name__)
            if video_id:
                done("Uploaded (video ID %s), but a later step failed (%s). Check the log "
                     "and add the link by hand if it is missing." % (video_id, type(exc).__name__))
            else:
                fail("Upload error: %s" % type(exc).__name__)
        finally:
            self._end()

    def get_upload_status(self):
        with self._up_lock:
            return dict(self._up, ok=True)


    # ---- page-facing: in-app viewer ---------------------------------------------
    def _viewer_load(self):
        try:
            with open(self._state_dir / "viewer_index.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _viewer_store(self, items):
        path = self._state_dir / "viewer_index.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items), encoding="utf-8")
        os.replace(tmp, path)

    def _viewer_use(self, item_id):
        """Look up one listed item, refresh its last_access and return it."""
        items = self._viewer_load()
        item = items.get(item_id) if isinstance(item_id, str) else None
        if item is None:
            raise _Refused("No such item in the viewer.")
        path = item["path"]
        if item["location"] == "app" and not _inside_viewer(path):
            raise _Refused("That item is outside the viewer folder.")
        if not os.path.isfile(path) or os.path.islink(path):
            raise _Refused("That file is no longer there.")
        item["last_access"] = time.time()
        self._viewer_store(items)
        return item

    @staticmethod
    def _viewer_error(exc):
        return {"ok": False, "error": str(exc) if isinstance(exc, _Refused)
                else "Viewer error: %s" % type(exc).__name__}

    def viewer_list(self):
        try:
            with self._viewer_lock:
                items, out, now = self._viewer_load(), [], time.time()
                for item_id, it in items.items():
                    if not os.path.isfile(it["path"]):
                        continue
                    it["last_access"] = now
                    out.append({"id": item_id, "name": it["name"],
                                "size_bytes": os.path.getsize(it["path"]),
                                "kind": _kind(it["path"]), "location": it["location"],
                                "expires_in_seconds": int(config.VIEWER_TTL_SECONDS)
                                if it["location"] == "app" else None})
                self._viewer_store(items)
            return {"ok": True, "items": out}
        except Exception as exc:  # noqa: BLE001
            return self._viewer_error(exc)

    def viewer_preview(self, item_id):
        """Reads only; the page must show "text" with textContent."""
        try:
            with self._viewer_lock:
                path = self._viewer_use(item_id)["path"]
                kind = _kind(path)
                limit = {"text": config.VIEWER_TEXT_PREVIEW_BYTES,
                         "image": config.VIEWER_IMAGE_PREVIEW_BYTES}.get(kind)
                if limit is None:
                    return {"ok": True, "kind": kind, "preview": False,
                            "reason": "No preview for this kind of file."}
                with open(path, "rb") as f:
                    data = f.read(limit + 1)
            if len(data) > limit:
                return {"ok": True, "kind": kind, "preview": False,
                        "reason": "Too large to preview (limit %d MB)." % (limit // 1024 ** 2)}
            if kind == "text":
                return {"ok": True, "kind": kind, "text": data.decode("utf-8-sig", "replace")}
            mime = IMAGE_MIME[os.path.splitext(path)[1].lower()]
            return {"ok": True, "kind": kind,
                    "data_url": "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))}
        except Exception as exc:  # noqa: BLE001
            return self._viewer_error(exc)

    def viewer_open_external(self, item_id):
        try:
            with self._viewer_lock:
                path = self._viewer_use(item_id)["path"]
            # Windows "opening" a program or script runs it, so only known safe types pass.
            if _kind(path) == "other" or os.path.splitext(path)[1].lower() in NEVER_OPEN_EXTS:
                raise _Refused("This file type is not opened from the app, because opening it "
                               "could run it. Save a copy instead.")
            if not hasattr(os, "startfile"):
                raise _Refused("Opening files is only supported on Windows.")
            os.startfile(path)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return self._viewer_error(exc)

    def viewer_save_copy(self, item_id, folder):
        try:
            with self._viewer_lock:
                item = self._viewer_use(item_id)
                if item["location"] != "app":
                    raise _Refused("This item is already saved.")
                if (not isinstance(folder, str) or not os.path.isdir(folder) or _is_protected(folder)
                        or _is_within(_norm(folder), _norm(_decode_work_dir()))):
                    raise _Refused("Choose a normal folder outside the app's work folder.")
                src = item["path"]
                dest = os.path.join(os.path.abspath(folder), os.path.basename(src))
                try:
                    out = open(dest, "xb")                    # never overwrites
                except FileExistsError:
                    raise _Refused("A file with that name is already in the folder.") from None
                try:
                    with out, open(src, "rb") as f:
                        shutil.copyfileobj(f, out, 1 << 20)
                    if os.path.getsize(dest) != os.path.getsize(src):
                        raise _Refused("The copy is incomplete and was removed.")
                except Exception:
                    os.remove(dest)                           # the file created just above
                    raise
            return {"ok": True, "path": dest}
        except Exception as exc:  # noqa: BLE001
            return self._viewer_error(exc)

    def viewer_sweep(self, remove_all=False):
        """Delete expired (or all) in-app items. Saved items are never touched."""
        deleted, failed = 0, []
        try:
            with self._viewer_lock:
                items, keep, groups = self._viewer_load(), {}, set()
                now = time.time()
                for item_id, it in items.items():
                    expired = remove_all or now - it["last_access"] > config.VIEWER_TTL_SECONDS
                    if it["location"] != "app" or not expired:
                        keep[item_id] = it
                        continue
                    try:
                        if not _inside_viewer(it["path"]):
                            raise PermissionError("outside the viewer folder")
                        os.remove(it["path"])
                        deleted += 1
                    except FileNotFoundError:
                        pass
                    except OSError as exc:                    # e.g. still open in another app
                        failed.append("%s: %s" % (it["name"], type(exc).__name__))
                        keep[item_id] = it
                        continue
                    groups.add(it["group"])
                for group in groups - {i["group"] for i in keep.values() if i["location"] == "app"}:
                    top = os.path.join(str(config.VIEWER_DIR), group)
                    if _inside_viewer(top):
                        for folder, _, _ in os.walk(top, topdown=False):
                            try:
                                os.rmdir(folder)              # removes empty folders only
                            except OSError:
                                pass
                if keep != items:
                    self._viewer_store(keep)
        except Exception as exc:  # noqa: BLE001
            failed.append("sweep: %s" % type(exc).__name__)
        return {"deleted": deleted, "failed": failed}

    def viewer_close(self):
        res = self.viewer_sweep(remove_all=True)
        if res["failed"]:
            return dict(res, ok=False, error="Some items could not be deleted.")
        return dict(res, ok=True)

    def _viewer_timer(self):
        while True:
            time.sleep(VIEWER_SWEEP_EVERY)
            self.viewer_sweep()


# --------------------------------------------------------------------------
def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    page = _resource_path("dashboard.html")
    if not os.path.isfile(page):
        raise FileNotFoundError("dashboard.html not found next to app.py")
    api = Api()
    window = webview.create_window(APP_TITLE, url=Path(page).as_uri(),
                                   js_api=api, width=1100, height=820)
    api._set_window(window)
    webview.start(private_mode=True, debug=False)   # private_mode: no saved form data
    api.viewer_sweep()                              # app exit


if __name__ == "__main__":
    run()
