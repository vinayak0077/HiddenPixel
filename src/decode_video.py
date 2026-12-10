"""
decode_video.py - Video Vault, Step 4 (decode side).

Reads a Video Vault video (local FFV1/MKV master or the H.264 4:4:4 upload
copy) as a stream of raw frames from ffmpeg, recovers every valid chunk, and
rebuilds missing chunks from the cross-frame XOR parity.

This module NEVER writes an output file. Frames come through a pipe, chunks
are held in memory, and the result is returned to the caller. Reassembly,
decryption, decompression and the SHA-256 check belong to the later steps,
and they must refuse to run unless `result.complete` is True.

All settings come from manifest.json (see MANIFEST KEYS below). The
per-frame work (sampling, Reed-Solomon, CRCs) and the process pool live in
parallel.py; the frame format is documented at the top of that file.

MANIFEST KEYS (top level, "video_settings" or "pipeline_settings" only)
-----------------------------------------------------------------------------
  frame_width / width            default 1920
  frame_height / height          default 1080
  cell_size / cell               default 8
  margin_cells / margin          default 1
  threshold                      default 128 (0-255, black is below it)
  black_is_one                   default true
  sync_tolerance                 default 0.05
  rs_block                       default 255
  rs_nsym                        parity bytes per block; or use rs_redundancy
  rs_redundancy                  default 0.20 -> nsym = round(rs_block * 0.20)
  parity_group / group_size      default 20 (data chunks per parity frame)
  chunk_size                     optional; checked against the derived value
  total_chunks / chunk_count     optional; learned from the frames if absent
  payload_bytes / encrypted_size optional; exact length of the encrypted
                                 stream, used to trim a rebuilt last chunk
  file_id                        hex string; the first 8 bytes are matched
  fps / frame_rate               optional; read from the video if absent
  frame_count                    optional; probed from the video if absent
  (ffmpeg_path / ffprobe_path in a manifest are ignored on purpose: a manifest
   must never decide which program gets run)

Usage:
    python decode_video.py VIDEO --manifest manifest.json [--workers N]
"""

from __future__ import annotations

import argparse
import collections
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable, Dict, List, Optional, Union

import numpy as np

from parallel import (
    KIND_DATA,
    KIND_PARITY,
    NO_WINDOW,
    STATUS_NAMES,
    FrameSpec,
    ParallelResult,
    build_layout,
    decode_frames_parallel,
)

__all__ = ["DecodeError", "DecodeResult", "decode_video", "load_manifest"]

ProgressCallback = Callable[[str, int, int, dict], None]


class DecodeError(Exception):
    """The video cannot be decoded at all (bad settings, no valid frames...)."""


@dataclass
class DecodeResult:
    """What decode_video returns. Everything is in memory; nothing is saved."""

    chunks: Dict[int, bytes]  # data chunk index -> payload (incl. rebuilt)
    total_chunks: int
    chunk_size: int
    missing: List[int]  # data chunks absent after reading the video
    rebuilt: List[int]  # of those, rebuilt from parity
    unrecoverable: List[int]  # still absent after parity rebuild
    counts: Dict[str, int]  # per-frame outcome totals and chunk statistics
    frame_status: bytearray  # one status code per frame (see STATUS_NAMES)
    frame_corrected: List[int]  # Reed-Solomon symbols corrected, per frame
    payload_bytes: Optional[int]  # exact stream length if the manifest has it
    warnings: List[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.total_chunks > 0 and not self.unrecoverable

    def ordered_chunks(self) -> List[bytes]:
        """Chunks in index order. Refuses to return a partial list."""
        if not self.complete:
            raise DecodeError(
                f"{len(self.unrecoverable)} chunk(s) could not be recovered: "
                f"{self.unrecoverable[:10]}{'...' if len(self.unrecoverable) > 10 else ''}"
            )
        return [self.chunks[i] for i in range(self.total_chunks)]

    def frame_status_names(self) -> List[str]:
        return [STATUS_NAMES.get(s, str(s)) for s in self.frame_status]


# --------------------------------------------------------------------------
# Manifest -> settings
# --------------------------------------------------------------------------


def load_manifest(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise DecodeError("manifest.json must contain a JSON object")
    return data


_SCOPES = ("video_settings", "pipeline_settings")


def _find(manifest: dict, *names: str, default=None):
    scopes = [manifest] + [manifest[k] for k in _SCOPES if isinstance(manifest.get(k), dict)]
    for scope in scopes:
        for name in names:
            if name in scope and scope[name] is not None:
                return scope[name]
    return default


def _to_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _num(manifest: dict, names, default, lo, hi, kind=int):
    """Read a numeric manifest field and enforce lo <= value <= hi."""
    if isinstance(names, str):
        names = (names,)
    raw = _find(manifest, *names, default=default)
    label = names[0]
    if isinstance(raw, bool):
        raise DecodeError(f"manifest {label} must be a number")
    try:
        value = kind(raw)
    except (TypeError, ValueError, OverflowError):
        raise DecodeError(f"manifest {label} is not a valid number") from None
    if kind is float and value != value:  # NaN
        raise DecodeError(f"manifest {label} is not a valid number")
    if not lo <= value <= hi:
        raise DecodeError(f"manifest {label} must be between {lo} and {hi}")
    return value


_RATE_RE = re.compile(r"^\s*(\d{1,6}(?:\.\d{1,6})?)(?:\s*/\s*(\d{1,6}))?\s*$")


def _parse_rate(value) -> Optional[float]:
    """Frame rate from '30', '30000/1001' or '29.97'; None unless 0 < fps <= 240."""
    if value is None or isinstance(value, bool):
        return None
    m = _RATE_RE.match(str(value))
    if not m:
        return None
    try:
        rate = float(Fraction(m.group(1)) / Fraction(m.group(2) or 1))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if 0 < rate <= 240 else None


def spec_from_manifest(manifest: dict) -> FrameSpec:
    block = _num(manifest, "rs_block", 255, 2, 255)
    nsym = _find(manifest, "rs_nsym")
    if nsym is None:
        red = _num(manifest, "rs_redundancy", 0.20, 0.0, 0.99, kind=float)
        nsym = round(block * red)
    nsym = _num({"rs_nsym": nsym}, "rs_nsym", 0, 0, block - 1)

    file_id = _find(manifest, "file_id")
    fid = None
    if file_id:
        try:
            fid = bytes.fromhex(str(file_id))[:8]
        except ValueError:
            raise DecodeError("manifest file_id is not a hex string") from None
        if len(fid) < 8:
            raise DecodeError("manifest file_id must be at least 8 bytes of hex")

    black_is_one = _find(manifest, "black_is_one", default=True)
    if not isinstance(black_is_one, bool):
        raise DecodeError("manifest black_is_one must be true or false")

    total = _find(manifest, "total_chunks", "chunk_count")
    if total is not None:
        total = _to_int(total)
        if total is None or total < 1:
            raise DecodeError("manifest total_chunks must be a positive whole number")

    return FrameSpec(
        width=_num(manifest, ("frame_width", "width"), 1920, 16, 8192),
        height=_num(manifest, ("frame_height", "height"), 1080, 16, 8192),
        cell=_num(manifest, ("cell_size", "cell"), 8, 1, 64),
        margin=_num(manifest, ("margin_cells", "margin"), 1, 0, 16),
        threshold=_num(manifest, "threshold", 128, 1, 255),
        black_is_one=black_is_one,
        sync_tolerance=_num(manifest, "sync_tolerance", 0.05, 0.0, 0.5, kind=float),
        rs_block=block,
        rs_nsym=nsym,
        parity_group=_num(manifest, ("parity_group", "group_size"), 20, 1, 1000),
        file_id=fid,
        total_chunks=total,
    )


# --------------------------------------------------------------------------
# ffmpeg
# --------------------------------------------------------------------------


def find_tool(name: str, override: Optional[str] = None) -> str:
    """Locate ffmpeg: override, env var, bundled next to the app, PATH."""
    if override:
        return override
    env = os.environ.get("VIDEO_VAULT_" + name.upper())
    if env:
        return env
    try:                                   # same lookup order as pack.py (A1): bin\ first
        import pack as _pack
        return _pack.find_tool(name)
    except Exception:                      # not importable / tool missing: fall through
        pass
    exe = name + (".exe" if os.name == "nt" else "")
    bases = [getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable),
             os.path.dirname(os.path.abspath(__file__))]
    for base in bases:
        if base:
            candidate = os.path.join(base, exe)
            if os.path.isfile(candidate):
                return candidate
    found = shutil.which(name)
    if not found:
        raise DecodeError(f"{name} was not found. Install it or set VIDEO_VAULT_{name.upper()}.")
    return found


def probe_video(video_path: str, ffmpeg: str) -> dict:
    """Describe the first video stream using ffmpeg only (no ffprobe).

    The packets are copied (not decoded) into the "framecrc" listing: a header
    with the time base and frame size, then one line per packet. -copyts keeps
    the file's own timestamps, so start_time is the real one.
    """
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-copyts", "-i", video_path,
           "-map", "0:v:0", "-c", "copy", "-f", "framecrc", "-"]
    try:
        out = subprocess.run(
            cmd, capture_output=True, check=True, timeout=600, creationflags=NO_WINDOW
        )
    except subprocess.CalledProcessError as exc:
        tail = exc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise DecodeError(f"ffmpeg could not read the video: {tail}") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DecodeError(f"ffmpeg could not run: {exc}") from None

    width = height = time_base = first_pts = None
    packets = 0
    try:
        for line in out.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("#tb 0:"):
                time_base = Fraction(line.split(":", 1)[1].strip())
            elif line.startswith("#dimensions 0:"):
                width, height = line.split(":", 1)[1].strip().split("x")
            elif line and not line.startswith("#"):
                pts = int(line.split(",")[2])
                first_pts = pts if first_pts is None else min(first_pts, pts)
                packets += 1
        start = float(first_pts * time_base) if packets and time_base else 0.0
    except (ValueError, IndexError, ZeroDivisionError, TypeError):
        raise DecodeError("could not read the video's stream information") from None
    if not packets:
        raise DecodeError("the video has no readable video frames")

    info = out.stderr.decode("utf-8", "replace")
    rate = re.search(r"Video:.*?([\d.]+) fps", info)
    return {
        "width": width,
        "height": height,
        "avg_frame_rate": rate.group(1) if rate else None,
        "start_time": start,
        "packets": packets,
    }


# --------------------------------------------------------------------------
# Parity rebuild
# --------------------------------------------------------------------------


def _rebuild_from_parity(
    chunks: Dict[int, bytes],
    parity: Dict[int, bytes],
    total: int,
    chunk_size: int,
    group_size: int,
    payload_bytes: Optional[int],
    warnings: List[str],
    progress: Optional[ProgressCallback],
) -> List[int]:
    """Rebuild chunks in place. A group can lose exactly one data chunk."""
    rebuilt: List[int] = []
    n_groups = -(-total // group_size)
    for g in range(n_groups):
        lo, hi = g * group_size, min((g + 1) * group_size, total)
        absent = [i for i in range(lo, hi) if i not in chunks]
        if len(absent) == 1 and g in parity:
            acc = np.frombuffer(parity[g], dtype=np.uint8).copy()
            for i in range(lo, hi):
                if i in chunks:
                    part = np.frombuffer(chunks[i], dtype=np.uint8)
                    acc[: len(part)] ^= part
            idx = absent[0]
            length = chunk_size
            if idx == total - 1:
                if payload_bytes is not None:
                    length = payload_bytes - idx * chunk_size
                    if not 0 < length <= chunk_size:
                        warnings.append(
                            f"payload_bytes in the manifest does not fit chunk {idx}; "
                            "left it unrecovered"
                        )
                        continue
                else:
                    warnings.append(
                        "the last chunk was rebuilt from parity but the manifest has "
                        "no payload_bytes, so its true length is unknown (zero padded)"
                    )
            chunks[idx] = acc[:length].tobytes()
            rebuilt.append(idx)
        if progress:
            progress("rebuild", g + 1, n_groups, {"rebuilt": len(rebuilt)})
    return rebuilt


# --------------------------------------------------------------------------
# Main entry point
# --------------------------------------------------------------------------


def decode_video(
    video_path: str,
    manifest: Union[str, dict],
    progress: Optional[ProgressCallback] = None,
    workers: Optional[int] = None,
) -> DecodeResult:
    """
    Decode `video_path` using the settings in `manifest` (a path to
    manifest.json, or the already loaded dict).

    progress(stage, done, total, info) is called for the stages
    "probe", "decode", "rebuild" and "done".

    Returns a DecodeResult. Writes nothing to disk.
    """
    if not os.path.isfile(video_path):
        raise DecodeError(f"video not found: {video_path}")
    if isinstance(manifest, str):
        manifest = load_manifest(manifest)

    spec = spec_from_manifest(manifest)
    try:
        layout = build_layout(spec)
    except ValueError as exc:
        raise DecodeError(f"manifest settings are not usable: {exc}") from None
    declared_chunk = _to_int(_find(manifest, "chunk_size"))
    if declared_chunk is not None and declared_chunk != layout.chunk_size:
        raise DecodeError(
            f"manifest chunk_size {declared_chunk} does not match the frame layout "
            f"({layout.chunk_size}); the manifest and decoder disagree on the format"
        )
    payload_bytes = _to_int(_find(manifest, "payload_bytes", "encrypted_size"))
    if payload_bytes is not None and payload_bytes < 1:
        raise DecodeError("manifest payload_bytes must be positive")

    ffmpeg = find_tool("ffmpeg")

    # ---- probe -----------------------------------------------------------
    if progress:
        progress("probe", 0, 1, {})
    stream = probe_video(video_path, ffmpeg)
    vw, vh = _to_int(stream.get("width")), _to_int(stream.get("height"))
    if (vw, vh) != (spec.width, spec.height):
        raise DecodeError(
            f"video is {vw}x{vh} but the manifest says {spec.width}x{spec.height}"
        )
    frame_rate = _parse_rate(_find(manifest, "fps", "frame_rate")) \
        or _parse_rate(stream["avg_frame_rate"])
    start_time = stream["start_time"]

    early_warnings: List[str] = []
    probed_frames = stream["packets"]
    declared_frames = _to_int(_find(manifest, "frame_count"))
    total_frames = probed_frames or declared_frames
    if not total_frames or total_frames < 1:
        raise DecodeError("could not determine how many frames the video has")
    if declared_frames and probed_frames and declared_frames != probed_frames:
        early_warnings.append(
            f"manifest frame_count {declared_frames} differs from the video's "
            f"{probed_frames} frames; using {probed_frames}"
        )
    if spec.total_chunks is not None and spec.total_chunks > total_frames:
        raise DecodeError(
            f"manifest total_chunks {spec.total_chunks} is more than the video's "
            f"{total_frames} frames"
        )
    if progress:
        progress("probe", 1, 1, {"frames": total_frames})

    # ---- decode all frames in parallel ------------------------------------
    par: ParallelResult = decode_frames_parallel(
        video_path,
        spec,
        total_frames,
        ffmpeg=ffmpeg,
        frame_rate=frame_rate,
        start_time=start_time,
        workers=workers,
        progress=progress,
    )

    counts: Dict[str, int] = collections.Counter(
        STATUS_NAMES.get(s, str(s)) for s in par.statuses
    )
    counts = {name: counts.get(name, 0) for name in STATUS_NAMES.values()}
    warnings: List[str] = list(early_warnings)
    if par.short_tasks:
        warnings.append(
            f"{par.short_tasks} frame range(s) ended early; some frames were not read"
        )

    # ---- total chunks -----------------------------------------------------
    total = spec.total_chunks
    if total is None:
        seen = collections.Counter(rec[2] for rec in par.records)
        if not seen:
            raise DecodeError(
                "no valid frames were decoded; frame statuses: "
                + json.dumps({k: v for k, v in counts.items() if v})
            )
        total = seen.most_common(1)[0][0]
        if not 0 < total <= total_frames:
            raise DecodeError(
                f"the frames claim {total} chunks, which is not possible for a "
                f"video of {total_frames} frames"
            )
        if len(seen) > 1:
            warnings.append(f"frames disagree on total_chunks: {dict(seen)}; using {total}")

    # ---- collect chunks by index, ignoring duplicates ---------------------
    chunks: Dict[int, bytes] = {}
    parity: Dict[int, bytes] = {}
    duplicates = conflicts = rejected = 0
    n_groups = -(-total // spec.parity_group)
    for kind, index, rec_total, payload in par.records:
        if rec_total != total:
            rejected += 1
            continue
        if kind == KIND_DATA:
            if index >= total or (index < total - 1 and len(payload) != layout.chunk_size):
                rejected += 1
                continue
            store = chunks
        elif kind == KIND_PARITY:
            if index >= n_groups:
                rejected += 1
                continue
            store = parity
        else:
            rejected += 1
            continue
        if index in store:
            duplicates += 1
            if store[index] != payload:
                conflicts += 1
            continue
        store[index] = payload
    if conflicts:
        warnings.append(f"{conflicts} duplicate frame(s) held different, CRC-valid data")

    missing = [i for i in range(total) if i not in chunks]

    # ---- rebuild from parity ------------------------------------------------
    rebuilt = _rebuild_from_parity(
        chunks, parity, total, layout.chunk_size, spec.parity_group,
        payload_bytes, warnings, progress,
    )
    unrecoverable = [i for i in range(total) if i not in chunks]

    if not unrecoverable and payload_bytes is not None:
        got = sum(len(chunks[i]) for i in range(total))
        if got != payload_bytes:
            warnings.append(
                f"recovered {got} bytes but the manifest says {payload_bytes}"
            )

    counts.update(
        frames_total=total_frames,
        frames_read=par.frames_read,
        data_chunks_found=total - len(missing),
        parity_chunks_found=len(parity),
        duplicate_frames=duplicates,
        rejected_records=rejected,
        corrected_symbols=sum(par.corrected),
        frames_with_corrections=sum(1 for c in par.corrected if c),
        chunks_total=total,
        chunks_rebuilt=len(rebuilt),
        chunks_unrecoverable=len(unrecoverable),
    )

    result = DecodeResult(
        chunks=chunks,
        total_chunks=total,
        chunk_size=layout.chunk_size,
        missing=missing,
        rebuilt=rebuilt,
        unrecoverable=unrecoverable,
        counts=counts,
        frame_status=par.statuses,
        frame_corrected=par.corrected,
        payload_bytes=payload_bytes,
        warnings=warnings,
    )
    if progress:
        progress("done", total - len(unrecoverable), total, {"complete": result.complete})
    return result


# --------------------------------------------------------------------------
# Command line (for testing; the app calls decode_video() directly)
# --------------------------------------------------------------------------


def _cli_progress(stage: str, done: int, total: int, info: dict) -> None:
    if stage == "decode" and total:
        print(f"\r  decoding frames {done}/{total} ({100 * done // total}%)", end="", flush=True)
        if done >= total:
            print()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Decode a Video Vault video in memory.")
    ap.add_argument("video", nargs="?", help="path to the video (asked for if omitted)")
    ap.add_argument("--manifest", default="manifest.json", help="path to manifest.json")
    ap.add_argument("--workers", type=int, default=None, help="process count (default: all logical cores)")
    args = ap.parse_args(argv)

    video = args.video or input("Path to the video: ").strip().strip('"')
    try:
        res = decode_video(video, args.manifest, progress=_cli_progress, workers=args.workers)
    except DecodeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(f"chunks: {len(res.chunks)}/{res.total_chunks} (chunk size {res.chunk_size})")
    print(f"missing before parity: {res.missing}")
    print(f"rebuilt from parity:   {res.rebuilt}")
    print(f"unrecoverable:         {res.unrecoverable}")
    print("per-frame counts:", json.dumps({k: v for k, v in res.counts.items() if v}))
    for w in res.warnings:
        print("warning:", w)
    print("COMPLETE" if res.complete else "INCOMPLETE - nothing was written")
    return 0 if res.complete else 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
