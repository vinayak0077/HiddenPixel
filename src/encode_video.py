"""encode_video.py - Video Vault step 3b: pipe raw frames into ffmpeg and write the manifest.

One ffmpeg process reads raw 8-bit grayscale 1920x1080 frames from stdin and writes two files:
  * <file_id>.master.mkv  - FFV1, lossless (the archive master)
  * <file_id>.upload.mp4  - H.264 High 4:4:4 Predictive (upload copy), no scaling
Both are written to a ".part" name first and renamed only when ffmpeg finishes cleanly.
Nothing is written as PNG; frames only ever exist in memory.

Then <file_id>.manifest.json is written atomically (tmp file, then rename).

The passphrase is never accepted or stored here. ffmpeg is called as a subprocess.

Run `python encode_video.py --selftest` for a small end-to-end test (needs ffmpeg on PATH).
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

import config
import render

# progress_callback(frames_done, frames_total_or_None, stage)
ProgressCallback = Callable[[int, Optional[int], str], None]


class EncodeError(RuntimeError):
    pass


@dataclass
class EncodeSettings:
    fps: float = 10.0                 # frames per second (configured value)
    ffmpeg_path: str = "ffmpeg"
    # FFV1 master
    ffv1_level: int = 3
    ffv1_slices: int = 4
    # H.264 upload copy
    x264_crf: int = config.UPLOAD_CRF  # 0 = lossless H.264 (project rule: lossless only)             # low CRF: 8x8 cells survive well; not lossless
    x264_preset: str = "slow"
    x264_keyint: int = 60
    workers: int = 1                  # >1 renders frames in parallel processes
    # fixed layout, recorded so the decoder can verify it
    width: int = render.FRAME_W
    height: int = render.FRAME_H
    cell_px: int = render.CELL
    grid_w: int = render.GRID_W
    grid_h: int = render.GRID_H
    margin_cells: int = render.MARGIN
    sync_cells: int = render.SYNC
    frame_capacity_bytes: int = render.FRAME_CAPACITY_BYTES
    black_is_one: bool = True


@dataclass
class EncodeResult:
    master_path: str
    upload_path: str
    manifest_path: str
    frame_count: int
    manifest: dict = field(default_factory=dict)


# ------------------------------------------------------------------ helpers
def _find_ffmpeg(settings: EncodeSettings) -> str:
    exe = shutil.which(settings.ffmpeg_path)
    if not exe:
        raise EncodeError(
            f"ffmpeg not found ('{settings.ffmpeg_path}'). Install it or set ffmpeg_path."
        )
    return exe


def _ffmpeg_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=15)
        return out.stdout.splitlines()[0] if out.stdout else "unknown"
    except Exception:
        return "unknown"


def _atomic_write_json(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _build_command(exe: str, s: EncodeSettings, master_part: Path, upload_part: Path) -> list[str]:
    size = f"{s.width}x{s.height}"
    return [
        exe, "-hide_banner", "-loglevel", "error", "-y",
        # input: raw grayscale frames on stdin
        "-f", "rawvideo", "-pix_fmt", "gray", "-s", size, "-framerate", repr(s.fps), "-i", "-",
        # output 1: FFV1 lossless master (gray stays gray, no conversion, no scaling)
        "-map", "0:v:0", "-c:v", "ffv1", "-level", str(s.ffv1_level),
        "-coder", "1", "-context", "1", "-g", "1", "-slices", str(s.ffv1_slices),
        "-slicecrc", "1", "-pix_fmt", "gray", "-r", repr(s.fps), "-f", "matroska", str(master_part),
        # output 2: H.264 4:4:4 upload copy (no -vf scale anywhere)
        "-map", "0:v:0", "-c:v", "libx264", "-preset", s.x264_preset, "-crf", str(s.x264_crf),
        "-pix_fmt", "yuv444p", "-profile:v", "high444", "-g", str(s.x264_keyint),
        "-r", repr(s.fps), "-movflags", "+faststart", "-f", "mp4", str(upload_part),
    ]


def _render_one(payload: bytes) -> bytes:
    # top-level so multiprocessing (spawn on Windows) can pickle it
    return render.render_frame_bytes(payload)


def _frame_bytes(chunks: Iterable[bytes], workers: int) -> Iterator[bytes]:
    if workers > 1:
        with mp.Pool(workers) as pool:
            yield from pool.imap(_render_one, chunks, chunksize=8)  # ordered
    else:
        for c in chunks:
            yield _render_one(c)


# ------------------------------------------------------------------ main API
def encode_chunks_to_video(
    chunks: Iterable[bytes],
    output_dir: str | os.PathLike,
    file_id: str,
    original_sha256: str,
    settings: Optional[EncodeSettings] = None,
    pipeline_settings: Optional[dict] = None,
    total_frames: Optional[int] = None,
    progress_callback: Optional[ProgressCallback] = None,
) -> EncodeResult:
    """Render every chunk to a frame, pipe frames to ffmpeg, write both videos + manifest.

    chunks            one bytes object per frame (data frames and parity frames, in order).
    file_id           used for output file names; letters, digits, '-' and '_' only.
    original_sha256   SHA-256 hex of the original input (before tar/zstd/age).
    pipeline_settings settings from earlier steps (zstd level, RS parity, group N, ...).
                      Must not contain secrets; a passphrase-looking key is rejected.
    total_frames      optional; taken from len(chunks) when possible.
    progress_callback progress_callback(frames_done, frames_total, stage); stages are
                      "encoding", "finalizing", "done".
    """
    s = settings or EncodeSettings()
    if not file_id or not all(ch.isalnum() or ch in "-_" for ch in file_id):
        raise EncodeError("file_id may only contain letters, digits, '-' and '_'")
    if len(original_sha256) != 64 or any(c not in "0123456789abcdefABCDEF" for c in original_sha256):
        raise EncodeError("original_sha256 must be a 64-character hex string")
    for key in (pipeline_settings or {}):
        if "pass" in str(key).lower() or "secret" in str(key).lower():
            raise EncodeError(f"refusing to write suspicious key '{key}' to the manifest")
    if s.fps <= 0:
        raise EncodeError("fps must be positive")
    if s.x264_crf != 0:
        raise EncodeError("x264_crf must be 0: the upload copy must be lossless")

    if total_frames is None:
        try:
            total_frames = len(chunks)  # type: ignore[arg-type]
        except TypeError:
            total_frames = None

    def report(done: int, stage: str) -> None:
        if progress_callback:
            progress_callback(done, total_frames, stage)

    exe = _find_ffmpeg(s)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    master = out_dir / f"{file_id}.master.mkv"
    upload = out_dir / f"{file_id}.upload.mp4"
    manifest_path = out_dir / f"{file_id}.manifest.json"
    master_part = master.with_name(master.name + ".part")
    upload_part = upload.with_name(upload.name + ".part")

    cmd = _build_command(exe, s, master_part, upload_part)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)

    # Drain stderr in a thread so ffmpeg never blocks on a full pipe.
    err_lines: list[str] = []

    def _drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_lines.append(line.decode("utf-8", "replace").rstrip())
            del err_lines[:-50]

    t = threading.Thread(target=_drain, daemon=True)
    t.start()

    frames = 0
    try:
        report(0, "encoding")
        assert proc.stdin is not None
        for raw in _frame_bytes(chunks, s.workers):
            proc.stdin.write(raw)
            frames += 1
            report(frames, "encoding")
        if frames == 0:
            raise EncodeError("no chunks to encode")
        report(frames, "finalizing")
        proc.stdin.close()
        rc = proc.wait()
        t.join(timeout=5)
        if rc != 0:
            raise EncodeError(f"ffmpeg failed (exit {rc}): " + " | ".join(err_lines[-8:]))
    except BrokenPipeError:
        proc.wait()
        t.join(timeout=5)
        _cleanup(master_part, upload_part)
        raise EncodeError("ffmpeg stopped early: " + " | ".join(err_lines[-8:])) from None
    except BaseException:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        _cleanup(master_part, upload_part)
        raise

    os.replace(master_part, master)
    os.replace(upload_part, upload)

    video_settings = asdict(s)
    video_settings.pop("ffmpeg_path", None)   # absolute, machine-specific: keeps manifests portable
    video_settings["ffmpeg_tool"] = "ffmpeg"

    manifest = {
        "video_settings": video_settings,
        "manifest_version": 1,
        "file_id": file_id,
        "original_sha256": original_sha256.lower(),
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "upload_codec": f"h264 high444 yuv444p (lossless, crf {s.x264_crf})",
        "frame_count": frames,
        "duration_seconds": frames / s.fps,
        "pipeline_settings": pipeline_settings or {},
        "outputs": {
            "master_mkv": master.name,
            "upload_mp4": upload.name,
            "master_codec": "ffv1 (lossless, gray)",
            "upload_codec": "h264 high444 yuv444p (crf 0, lossless encode; a platform re-encode is lossy)",
        },
        "ffmpeg_version": _ffmpeg_version(exe),
        "video_id": None,  # filled in later if uploaded to YouTube
    }
    _atomic_write_json(manifest_path, manifest)
    report(frames, "done")

    return EncodeResult(str(master), str(upload), str(manifest_path), frames, manifest)


def _cleanup(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ self test
def _selftest() -> None:
    import hashlib
    import random

    rng = random.Random(7)
    chunks = [bytes(rng.randrange(256) for _ in range(render.FRAME_CAPACITY_BYTES))
              for _ in range(9)]
    chunks.append(b"last frame, short")  # zero-padded by render

    def cb(done: int, total: Optional[int], stage: str) -> None:
        print(f"  [{stage}] {done}/{total}")

    with tempfile.TemporaryDirectory() as tmp:
        res = encode_chunks_to_video(
            chunks, tmp, "selftest",
            hashlib.sha256(b"selftest").hexdigest(),
            settings=EncodeSettings(fps=5, x264_preset="veryfast"),
            pipeline_settings={"zstd_level": 3, "rs_redundancy": 0.20, "xor_group": 20},
            progress_callback=cb,
        )
        for p in (res.master_path, res.upload_path, res.manifest_path):
            print(f"  {Path(p).name}: {Path(p).stat().st_size} bytes")
        assert res.frame_count == len(chunks)
        assert json.loads(Path(res.manifest_path).read_text())["frame_count"] == len(chunks)
    print("encode_video.py self-test passed")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        print(__doc__)
