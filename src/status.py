#!/usr/bin/env python3
"""status.py - Video Vault progress reporting (Step 5).

A Status object tracks named tasks for one encode or decode run and writes
status.json atomically (write "<path>.tmp", fsync, then os.replace onto the
final name) so a reader such as dashboard.html never sees a half-written file.

What can and cannot appear in status.json
-----------------------------------------
* Task keys/labels are fixed by this module. They are not user input.
* Counters are numbers only, with names matching [a-z][a-z0-9_]{0,31}.
  A string, a path, or a passphrase cannot be stored as a counter.
* Free-text messages are optional, short, and cleaned: control characters are
  removed, text is truncated, any secret registered with add_redaction() is
  replaced, and (unless include_filenames=True) path-like text and file names
  with common extensions are replaced by "[path]". This is a backstop; callers
  should still never pass filenames or secrets in messages.
* The result's output_name is stored only when include_filenames=True.
* There is no API that takes a passphrase or decrypted data. add_redaction()
  keeps a secret in memory only, never serializes it, and ignores short values.

Threading / multiprocessing
---------------------------
Status is thread-safe. It is meant to live in the parent process only: workers
send counts back (queue, Pool results) and the parent calls update()/bump().
Status objects refuse to be pickled so they cannot be shipped to workers.

Typical use
-----------
    st = Status("status.json", "encode", upload=False)
    with st.task("compression") as t:
        t.update(done=10, total=100, unit="MB", ratio_x100=312)
    ...
    st.finish(True, "Saved", verified=True)

Self-test and demo
------------------
    python status.py --selftest
    python status.py --demo decode            # writes ./status.json for ~20 s
    python status.py --demo encode --stall    # pauses to trigger the stall warning
    python status.py --demo decode --fail     # ends in a failure
"""

from __future__ import annotations

import argparse
import json
import math
import numbers
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 1

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

# (key, label, weight). Weights are rough shares of total wall time and only
# drive the overall progress bar.
ENCODE_TASKS: Tuple[Tuple[str, str, int], ...] = (
    ("input_prep", "Preparing input", 5),
    ("compression", "Compressing (zstd)", 15),
    ("encryption", "Encrypting (age)", 10),
    ("chunking", "Splitting into chunks", 5),
    ("rendering", "Rendering frames", 25),
    ("ffmpeg_encoding", "Encoding video (ffmpeg)", 30),
    ("manifest", "Writing manifest", 2),
    ("youtube_upload", "Uploading to YouTube", 20),  # only when upload=True
)

DECODE_TASKS: Tuple[Tuple[str, str, int], ...] = (
    ("read_manifest", "Reading manifest", 2),
    ("read_frames", "Reading video frames", 30),
    ("sample_rs_decode", "Sampling and Reed-Solomon decoding", 25),
    ("parity_recovery", "Recovering missing chunks (parity)", 8),
    ("reassemble", "Reassembling data", 5),
    ("decrypt", "Decrypting (age)", 10),
    ("decompress", "Decompressing (zstd)", 8),
    ("verify", "Verifying SHA-256", 5),
    ("save", "Saving output", 5),
)

# Only added to a decode run when the video has to be downloaded first.
DOWNLOAD_TASK: Tuple[str, str, int] = ("download", "Downloading from YouTube", 15)

MAX_COUNTERS_PER_TASK = 24
MAX_MISSING_LISTED = 200
MAX_TEXT = 200

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_PATH_RES = (
    re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*"),  # C:\dir\file
    re.compile(r"\\\\[^\s\"'<>|]+"),  # \\server\share
    re.compile(r"(?<![\w.])/(?:[\w.\-~@+%]+/)+[\w.\-~@+%]*"),  # /unix/path
    re.compile(
        r"\b[\w\-]+(?:\.[\w\-]+)*\."
        r"(?:tar|zst|age|mkv|mp4|zip|json|bin|txt|log|py|exe|ffv1)\b",
        re.IGNORECASE,
    ),
)


def _number(value: Any, what: str) -> Any:
    """Return value as a plain int or finite float, or raise."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise TypeError("%s must be a number, not %s" % (what, type(value).__name__))
    if isinstance(value, numbers.Integral):  # also covers numpy integers
        return int(value)
    f = float(value)
    if not math.isfinite(f):
        raise ValueError("%s must be finite" % what)
    return round(f, 4)


def _count(value: Any, what: str) -> Any:
    v = _number(value, what)
    if v < 0:
        raise ValueError("%s must not be negative" % what)
    return v


def _pct(value: Any) -> float:
    v = float(_number(value, "percent"))
    return round(min(100.0, max(0.0, v)), 2)


def _elapsed(t0: Optional[float], t1: Optional[float]) -> float:
    if t0 is None:
        return 0.0
    end = t1 if t1 is not None else time.monotonic()
    return round(max(0.0, end - t0), 2)


class _Task:
    __slots__ = (
        "key", "label", "weight", "state", "percent", "done", "total", "unit",
        "counters", "message", "started_at", "finished_at", "t0", "t1",
    )

    def __init__(self, key: str, label: str, weight: int) -> None:
        self.key = key
        self.label = label
        self.weight = weight
        self.state = PENDING
        self.percent = 0.0
        self.done: Optional[Any] = None
        self.total: Optional[Any] = None
        self.unit = ""
        self.counters: Dict[str, Any] = {}
        self.message = ""
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.t0: Optional[float] = None
        self.t1: Optional[float] = None


class _TaskContext:
    """`with status.task("key") as t:` starts the task, completes it on a clean
    exit, and fails it (recording only the exception class name) otherwise."""

    def __init__(self, status: "Status", key: str) -> None:
        self._status = status
        self._key = key

    def __enter__(self) -> "_TaskContext":
        self._status.start(self._key)
        return self

    def update(self, **kwargs: Any) -> None:
        self._status.update(self._key, **kwargs)

    def bump(self, **deltas: Any) -> None:
        self._status.bump(self._key, **deltas)

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self._status.fail(self._key, exc_type.__name__)
        else:
            self._status.complete(self._key)
        return False  # never swallow the exception


class Status:
    def __init__(
        self,
        path: "os.PathLike[str] | str",
        mode: str,
        *,
        upload: bool = False,
        download: bool = False,
        include_filenames: bool = False,
        stall_seconds: int = 20,
        min_write_interval: float = 0.25,
    ) -> None:
        if mode not in ("encode", "decode"):
            raise ValueError("mode must be 'encode' or 'decode'")
        self._path = os.fspath(path)
        self._tmp = self._path + ".tmp"
        self._mode = mode
        self._include_filenames = bool(include_filenames)
        self._stall_seconds = max(1, int(stall_seconds))
        self._min_interval = max(0.0, float(min_write_interval))
        self._lock = threading.RLock()
        self._secrets: List[str] = []
        self.write_errors = 0

        defs = ENCODE_TASKS if mode == "encode" else DECODE_TASKS
        if mode == "encode" and not upload:
            defs = tuple(d for d in defs if d[0] != "youtube_upload")
        if mode == "decode" and download:
            defs = (DOWNLOAD_TASK,) + defs
        self._order = [d[0] for d in defs]
        self._tasks: Dict[str, _Task] = {d[0]: _Task(*d) for d in defs}

        self._run_id = uuid.uuid4().hex[:12]
        self._seq = 0
        self._started_at: Optional[float] = None
        self._t0: Optional[float] = None
        self._t1: Optional[float] = None
        self._finished_at: Optional[float] = None
        self._missing: Optional[Dict[str, Any]] = None
        self._result: Optional[Dict[str, Any]] = None
        self._last_write = 0.0

        folder = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(folder, exist_ok=True)
        self._write(force=True)

    def __reduce__(self):  # pragma: no cover - guard only
        raise TypeError("Status cannot be pickled; report from the parent process")

    # ------------------------------------------------------------------ info

    @property
    def path(self) -> str:
        return self._path

    @property
    def task_keys(self) -> List[str]:
        return list(self._order)

    def add_redaction(self, secret: str) -> None:
        """Keep a secret in memory so it is scrubbed from any text written.
        It is never serialized. Values shorter than 4 characters are ignored."""
        if isinstance(secret, str) and len(secret) >= 4:
            with self._lock:
                self._secrets.append(secret)
                self._secrets.sort(key=len, reverse=True)

    # ---------------------------------------------------------------- tasks

    def task(self, key: str) -> _TaskContext:
        self._get(key)
        return _TaskContext(self, key)

    def start(self, key: str) -> None:
        with self._lock:
            t = self._get(key)
            if t.state == PENDING:
                self._start_locked(t)
                self._write(force=True)

    def update(
        self,
        key: str,
        *,
        done: Any = None,
        total: Any = None,
        percent: Any = None,
        unit: Optional[str] = None,
        message: Optional[str] = None,
        **counters: Any,
    ) -> None:
        """Report progress. Percent is `percent` if given, else done/total.
        Extra keyword arguments are numeric counters (set, not added)."""
        with self._lock:
            t = self._get(key)
            if t.state in (DONE, FAILED):
                return
            if t.state == PENDING:
                self._start_locked(t)
            if done is not None:
                t.done = _count(done, "done")
            if total is not None:
                t.total = _count(total, "total")
            if unit is not None:
                t.unit = self._clean_text(unit)[:24]
            if message is not None:
                t.message = self._clean_text(message)
            if counters:
                self._set_counters(t, counters, add=False)
            if percent is not None:
                t.percent = _pct(percent)
            elif t.total and t.done is not None:
                t.percent = _pct(100.0 * t.done / t.total)
            self._write(force=False)

    def bump(self, key: str, **deltas: Any) -> None:
        """Add to numeric counters (handy when merging results from workers)."""
        with self._lock:
            t = self._get(key)
            if t.state in (DONE, FAILED):
                return
            if t.state == PENDING:
                self._start_locked(t)
            self._set_counters(t, deltas, add=True)
            self._write(force=False)

    def complete(self, key: str, message: Optional[str] = None, **counters: Any) -> None:
        with self._lock:
            t = self._get(key)
            if t.state in (DONE, FAILED):
                return
            if t.state == PENDING:
                self._start_locked(t)
            if message is not None:
                t.message = self._clean_text(message)
            if counters:
                self._set_counters(t, counters, add=False)
            t.state = DONE
            t.percent = 100.0
            t.finished_at = time.time()
            t.t1 = time.monotonic()
            self._write(force=True)

    def fail(self, key: str, message: str = "Failed") -> None:
        """Mark a task failed. This also fails the run and sets the result."""
        with self._lock:
            t = self._get(key)
            if t.state == DONE:
                return
            if t.state == PENDING:
                self._start_locked(t)
            clean = self._clean_text(message) or "Failed"
            t.state = FAILED
            t.message = clean
            t.finished_at = time.time()
            t.t1 = time.monotonic()
            self._result = {"ok": False, "message": clean}
            self._end_clock()
            self._write(force=True)

    # --------------------------------------------------------------- global

    def set_missing_chunks(self, indices: Iterable[int], total: Optional[int] = None) -> None:
        """Record which chunk indices are currently missing (decode). Pass an
        empty list once everything is recovered."""
        with self._lock:
            clean = sorted({int(i) for i in indices if not isinstance(i, bool) and int(i) >= 0})
            self._missing = {
                "count": len(clean),
                "indices": clean[:MAX_MISSING_LISTED],
                "truncated": len(clean) > MAX_MISSING_LISTED,
                "total": None if total is None else _count(total, "total"),
            }
            self._write(force=False)

    def finish(
        self,
        ok: bool,
        message: str = "",
        *,
        verified: Optional[bool] = None,
        output_name: Optional[str] = None,
    ) -> None:
        """Set the final result banner. For decode, call with ok=True only after
        the SHA-256 check passed and the output was saved."""
        with self._lock:
            res: Dict[str, Any] = {"ok": bool(ok), "message": self._clean_text(message)}
            if verified is not None:
                res["verified"] = bool(verified)
            if output_name is not None and self._include_filenames:
                base = re.split(r"[\\/]", str(output_name))[-1]
                res["output_name"] = self._clean_text(base)
            self._result = res
            self._end_clock()
            self._write(force=True)

    def flush(self) -> None:
        """Force a write now (throttled updates may still be pending)."""
        with self._lock:
            self._write(force=True)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return self._build()

    # ------------------------------------------------------------- internals

    def _get(self, key: str) -> _Task:
        try:
            return self._tasks[key]
        except KeyError:
            raise KeyError("unknown task %r for mode %r" % (key, self._mode)) from None

    def _start_locked(self, t: _Task) -> None:
        if self._t0 is None:
            self._t0 = time.monotonic()
            self._started_at = time.time()
        t.state = RUNNING
        t.started_at = time.time()
        t.t0 = time.monotonic()

    def _end_clock(self) -> None:
        if self._t1 is None:
            self._t1 = time.monotonic()
            self._finished_at = time.time()

    def _set_counters(self, t: _Task, counters: Dict[str, Any], add: bool) -> None:
        for name, value in counters.items():
            if not _NAME_RE.match(name):
                raise ValueError("invalid counter name %r" % name)
            if name not in t.counters and len(t.counters) >= MAX_COUNTERS_PER_TASK:
                raise ValueError("too many counters on task %r" % t.key)
            v = _number(value, "counter %s" % name)
            if add and name in t.counters:
                v = _number(t.counters[name] + v, "counter %s" % name)
            t.counters[name] = v

    def _clean_text(self, value: Any) -> str:
        text = str(value)
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        text = _CTRL_RE.sub(" ", text)
        if not self._include_filenames:
            for rx in _PATH_RES:
                text = rx.sub("[path]", text)
        text = text.strip()
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 1] + "\u2026"
        return text

    def _overall_state(self) -> str:
        any_failed = any(t.state == FAILED for t in self._tasks.values())
        if self._result is not None:
            return DONE if (self._result["ok"] and not any_failed) else FAILED
        if any_failed:
            return FAILED
        return RUNNING if self._t0 is not None else PENDING

    def _build(self) -> Dict[str, Any]:
        total_w = sum(t.weight for t in self._tasks.values()) or 1
        acc = 0.0
        tasks = []
        for key in self._order:
            t = self._tasks[key]
            acc += t.weight * (100.0 if t.state == DONE else t.percent)
            tasks.append({
                "key": t.key,
                "label": t.label,
                "state": t.state,
                "percent": 100.0 if t.state == DONE else t.percent,
                "weight": t.weight,
                "done": t.done,
                "total": t.total,
                "unit": t.unit,
                "counters": dict(t.counters),
                "message": t.message,
                "started_at": t.started_at,
                "finished_at": t.finished_at,
                "elapsed_seconds": _elapsed(t.t0, t.t1),
            })
        state = self._overall_state()
        overall = round(acc / total_w, 2)
        if state == DONE:
            overall = 100.0
        return {
            "schema": SCHEMA_VERSION,
            "run_id": self._run_id,
            "mode": self._mode,
            "seq": self._seq,
            "state": state,
            "started_at": self._started_at,
            "updated_at": time.time(),
            "finished_at": self._finished_at,
            "elapsed_seconds": _elapsed(self._t0, self._t1),
            "stall_seconds": self._stall_seconds,
            "overall_percent": overall,
            "tasks": tasks,
            "missing_chunks": self._missing,
            "result": self._result,
        }

    def _write(self, force: bool) -> None:
        now = time.monotonic()
        if not force and (now - self._last_write) < self._min_interval:
            return
        self._seq += 1
        text = json.dumps(self._build(), ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        self._last_write = now
        if not self._atomic_write(text):
            self.write_errors += 1

    def _atomic_write(self, text: str) -> bool:
        # On Windows os.replace can fail briefly if a reader has the file open,
        # so retry a few times. Progress reporting must never crash the pipeline.
        for attempt in range(6):
            try:
                with open(self._tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(self._tmp, self._path)
                return True
            except OSError:
                time.sleep(0.02 * (attempt + 1))
        try:
            os.remove(self._tmp)
        except OSError:
            pass
        return False


# ------------------------------------------------------------------ selftest


def _selftest() -> None:
    secret = "correct-horse-battery"
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "status.json")

        def load() -> Dict[str, Any]:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

        st = Status(path, "decode", min_write_interval=0)
        assert load()["state"] == "pending" and len(load()["tasks"]) == 9
        assert [t["key"] for t in load()["tasks"]][:3] == ["read_manifest", "read_frames", "sample_rs_decode"]
        assert load()["missing_chunks"] is None

        st.add_redaction(secret)
        st.start("read_manifest")
        st.update("read_manifest", message="opened C:\\Users\\bob\\vault.mkv using " + secret)
        doc = load()
        assert doc["state"] == "running"
        msg = doc["tasks"][0]["message"]
        assert secret not in msg and "bob" not in msg and "vault.mkv" not in msg, msg

        for bad in ({"note": "text"}, {"flag": True}):
            try:
                st.update("read_frames", **bad)
            except TypeError:
                pass
            else:
                raise AssertionError("non-numeric counter accepted")
        try:
            st.update("read_frames", **{"Bad-Name": 1})
        except ValueError:
            pass
        else:
            raise AssertionError("bad counter name accepted")

        st.complete("read_manifest")
        st.update("read_frames", done=50, total=200, unit="frames", crc_failures=2)
        st.bump("read_frames", crc_failures=3)
        t = load()["tasks"][1]
        assert t["percent"] == 25.0 and t["counters"]["crc_failures"] == 5, t
        assert 0 < load()["overall_percent"] < 10

        st.set_missing_chunks([5, 3, 3, 9], total=100)
        mc = load()["missing_chunks"]
        assert mc["count"] == 3 and mc["indices"] == [3, 5, 9], mc
        assert not os.path.exists(path + ".tmp")

        st.complete("read_frames")
        st.update("read_frames", done=1)  # ignored: already done
        assert load()["tasks"][1]["state"] == "done"

        try:
            with st.task("sample_rs_decode"):
                raise RuntimeError("secret detail " + secret)
        except RuntimeError:
            pass
        doc = load()
        assert doc["state"] == "failed" and doc["result"]["ok"] is False
        assert doc["tasks"][2]["state"] == "failed" and doc["tasks"][2]["message"] == "RuntimeError"
        assert secret not in json.dumps(doc)

        # output_name only with opt-in
        st2 = Status(path, "encode", upload=True, min_write_interval=0)
        assert load()["tasks"][-1]["key"] == "youtube_upload"
        st2.finish(True, "done", verified=True, output_name="C:\\x\\my video.mkv")
        assert "output_name" not in load()["result"] and load()["state"] == "done"
        st3 = Status(path, "encode", include_filenames=True, min_write_interval=0)
        assert [t["key"] for t in load()["tasks"]][-1] == "manifest"
        st3.finish(True, "done", output_name="C:\\x\\my video.mkv")
        assert load()["result"]["output_name"] == "my video.mkv"
        assert not os.path.exists(path + ".tmp")

        try:
            st3.update("nope")
        except KeyError:
            pass
        else:
            raise AssertionError("unknown task accepted")
    print("selftest ok")


# ---------------------------------------------------------------------- demo

_DEMO_UNITS = {
    "input_prep": "files", "compression": "MB", "encryption": "MB", "chunking": "chunks",
    "rendering": "frames", "ffmpeg_encoding": "frames", "youtube_upload": "MB",
    "read_frames": "frames", "sample_rs_decode": "frames", "parity_recovery": "groups",
    "reassemble": "chunks", "decrypt": "MB", "decompress": "MB",
}


def _demo(mode: str, out: str, stall: bool, fail: bool) -> None:
    st = Status(out, mode, upload=(mode == "encode"), stall_seconds=8)
    keys = st.task_keys
    print("writing %s (%s); open dashboard.html via a local web server" % (out, mode))
    try:
        for key in keys:
            with st.task(key) as t:
                total = 40
                for i in range(total + 1):
                    if stall and key == keys[1] and i == 20:
                        time.sleep(15)
                    if fail and key == keys[-2] and i == 10:
                        raise RuntimeError("demo failure")
                    extra: Dict[str, int] = {}
                    if key == "sample_rs_decode":
                        extra = {"rs_corrected": i * 3, "crc_failures": i // 15}
                    t.update(done=i, total=total, unit=_DEMO_UNITS.get(key, "steps"), **extra)
                    time.sleep(0.04)
            if key == "sample_rs_decode":
                st.set_missing_chunks([3, 4, 5, 17, 40, 41], total=120)
            if key == "parity_recovery":
                st.set_missing_chunks([], total=120)
        st.finish(True, "Demo finished", verified=True)
    except RuntimeError:
        pass  # already recorded as a failed task and failed result
    st.flush()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Video Vault status writer (self-test / demo)")
    ap.add_argument("--selftest", action="store_true", help="run built-in checks")
    ap.add_argument("--demo", choices=("encode", "decode"), help="simulate a run")
    ap.add_argument("--out", default="status.json", help="demo output path")
    ap.add_argument("--stall", action="store_true", help="demo: pause to trigger the stall warning")
    ap.add_argument("--fail", action="store_true", help="demo: end with a failed task")
    args = ap.parse_args(argv)
    if args.selftest:
        _selftest()
    elif args.demo:
        _demo(args.demo, args.out, args.stall, args.fail)
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
