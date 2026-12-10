"""
parallel.py - Video Vault, Step 4 (decode side).

Frame-level decoding plus the multiprocessing driver that splits the frame
range across a pool of worker processes.

What lives here
---------------
* FrameSpec / Layout   - the frame geometry, built from manifest.json settings.
* decode_frame()       - NumPy sampling of one frame: sync check, center-pixel
                         sampling of every 8x8 cell, threshold, pack bits to
                         bytes, per-frame Reed-Solomon, header + payload CRCs.
* split_ranges()       - cut [0, total_frames) into contiguous task ranges.
* decode_frames_parallel() - run the ranges on a pool sized to the CPU's
                         logical cores. Each worker streams raw frames from
                         its own ffmpeg process (a pipe, nothing is written
                         to disk).

Nothing in this module writes files. Frames travel ffmpeg -> pipe -> NumPy.

Frame format (must match the encoder)
-------------------------------------
Cell grid: (height // cell) rows x (width // cell) columns (1080p, 8 px
cells -> 135 x 240). black = 1, white = 0.

* Margin: the outer `margin` ring of cells is white (0).
* Sync rows: the first row inside the margin alternates 1,0,1,0,... starting
  with 1; the last row inside the margin alternates 0,1,0,1,... starting
  with 0. Both span the columns inside the margin.
* Data region: all remaining cells, row-major, bits packed MSB first.
  frame_bytes = n_data_cells // 8 (trailing bits are ignored).
* Reed-Solomon: the frame bytes are split into back-to-back codewords of
  `rs_block` bytes (255) with `rs_nsym` parity bytes each (51 ~ 20 %). Any
  bytes left over after the last whole codeword are padding and ignored.
* The decoded codewords concatenate to `frame_data` bytes:

      HEADER (26 bytes, big endian)
          2s  magic            b"VV"
          B   format version   1
          B   kind             0 = data chunk, 1 = parity chunk
          8s  file id          first 8 bytes of the manifest file ID
          I   index            data: chunk index, parity: group number
          I   total chunks     number of data chunks in the file
          H   payload length   bytes of payload that follow
          I   header CRC-32    over the 22 bytes above
      PAYLOAD (payload length bytes)
      PAYLOAD CRC-32 (4 bytes, big endian)
      zero padding up to frame_data

  chunk_size = frame_data - 26 - 4. Every data chunk except the last is
  exactly chunk_size bytes; the last may be shorter. A parity chunk is the
  XOR of the (zero padded to chunk_size) data chunks of its group and is
  always chunk_size bytes.

Windows / PyInstaller: call multiprocessing.freeze_support() at the top of
the program entry point (decode_video.py does this in its __main__ block).
"""

from __future__ import annotations

import collections
import functools
import multiprocessing
import os
import struct
import subprocess
import threading
import zlib
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
from reedsolo import RSCodec, ReedSolomonError

__all__ = [
    "FrameSpec",
    "Layout",
    "build_layout",
    "decode_frame",
    "split_ranges",
    "decode_frames_parallel",
    "ParallelResult",
    "STATUS_NAMES",
    "KIND_DATA",
    "KIND_PARITY",
    "HEADER_SIZE",
    "TRAILER_SIZE",
    "NO_WINDOW",
]

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

MAGIC = b"VV"
FORMAT_VERSION = 1
KIND_DATA = 0
KIND_PARITY = 1

_HEADER_BODY = struct.Struct(">2sBB8sIIH")
_CRC = struct.Struct(">I")
HEADER_SIZE = _HEADER_BODY.size + _CRC.size  # 26
TRAILER_SIZE = _CRC.size  # 4

# Per-frame status codes (one byte per frame in the status array).
ST_NOT_READ = 0
ST_OK_DATA = 1
ST_OK_PARITY = 2
ST_BAD_SYNC = 3
ST_BAD_RS = 4
ST_BAD_HEADER = 5
ST_BAD_PAYLOAD = 6
ST_FOREIGN = 7  # valid frame, but from another file / wrong total

STATUS_NAMES: Dict[int, str] = {
    ST_NOT_READ: "not_read",
    ST_OK_DATA: "ok_data",
    ST_OK_PARITY: "ok_parity",
    ST_BAD_SYNC: "bad_sync",
    ST_BAD_RS: "bad_reed_solomon",
    ST_BAD_HEADER: "bad_header",
    ST_BAD_PAYLOAD: "bad_payload_crc",
    ST_FOREIGN: "foreign_frame",
}

# Hide the console window when ffmpeg is started from a windowed
# (pywebview / PyInstaller) program on Windows.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

ProgressCallback = Callable[[str, int, int, dict], None]

# A decoded chunk: (kind, index, total_chunks, payload_bytes)
Record = Tuple[int, int, int, bytes]


# --------------------------------------------------------------------------
# Frame geometry
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FrameSpec:
    """Everything the per-frame decoder needs. Built from manifest.json."""

    width: int = 1920
    height: int = 1080
    cell: int = 8
    margin: int = 1
    threshold: int = 128
    black_is_one: bool = True
    sync_tolerance: float = 0.05  # fraction of sync/margin cells allowed wrong
    rs_block: int = 255
    rs_nsym: int = 51
    parity_group: int = 20
    file_id: Optional[bytes] = None  # 8 bytes, or None to accept any file
    total_chunks: Optional[int] = None  # None: learn it from the frames


@dataclass
class Layout:
    rows: int
    cols: int
    sync_mask: np.ndarray  # bool (rows, cols): cells that are checked
    sync_expect_flat: np.ndarray  # bool: expected value of the masked cells
    sync_limit: int  # max mismatching cells before a frame is rejected
    r0: int
    r1: int
    c0: int
    c1: int
    frame_bytes: int  # bytes carried by one frame's data cells
    n_blocks: int  # whole RS codewords per frame
    data_per_block: int
    frame_data: int  # bytes after RS decoding
    chunk_size: int  # payload bytes per full chunk


@functools.lru_cache(maxsize=8)
def build_layout(spec: FrameSpec) -> Layout:
    cell, m = spec.cell, spec.margin
    cols, rows = spec.width // cell, spec.height // cell
    if cell < 2 or m < 0 or rows < 2 * m + 4 or cols < 2 * m + 16:
        raise ValueError("frame geometry is too small for the sync pattern")
    if not (0 < spec.rs_nsym < spec.rs_block <= 255):
        raise ValueError("need 0 < rs_nsym < rs_block <= 255")

    mask = np.zeros((rows, cols), dtype=bool)
    expect = np.zeros((rows, cols), dtype=bool)  # margin ring expects white

    if m:
        mask[:m, :] = True
        mask[rows - m:, :] = True
        mask[:, :m] = True
        mask[:, cols - m:] = True
    top, bottom = m, rows - 1 - m
    k = np.arange(cols - 2 * m)
    mask[top, m:cols - m] = True
    expect[top, m:cols - m] = (k % 2) == 0
    mask[bottom, m:cols - m] = True
    expect[bottom, m:cols - m] = (k % 2) == 1

    r0, r1, c0, c1 = m + 1, rows - m - 1, m, cols - m
    n_cells = (r1 - r0) * (c1 - c0)
    frame_bytes = n_cells // 8
    n_blocks = frame_bytes // spec.rs_block
    if n_blocks < 1:
        raise ValueError("frame is too small for one Reed-Solomon block")
    data_per_block = spec.rs_block - spec.rs_nsym
    frame_data = n_blocks * data_per_block
    chunk_size = frame_data - HEADER_SIZE - TRAILER_SIZE
    if chunk_size <= 0:
        raise ValueError("no room for payload after header and CRC")

    return Layout(
        rows=rows,
        cols=cols,
        sync_mask=mask,
        sync_expect_flat=expect[mask],
        sync_limit=int(spec.sync_tolerance * int(mask.sum())),
        r0=r0,
        r1=r1,
        c0=c0,
        c1=c1,
        frame_bytes=frame_bytes,
        n_blocks=n_blocks,
        data_per_block=data_per_block,
        frame_data=frame_data,
        chunk_size=chunk_size,
    )


# --------------------------------------------------------------------------
# Single frame decoding
# --------------------------------------------------------------------------

_CODECS: Dict[Tuple[int, int], RSCodec] = {}


def _codec(spec: FrameSpec) -> RSCodec:
    key = (spec.rs_nsym, spec.rs_block)
    codec = _CODECS.get(key)
    if codec is None:
        codec = RSCodec(spec.rs_nsym, nsize=spec.rs_block)
        _CODECS[key] = codec
    return codec


def _rs_decode_frame(raw: bytes, spec: FrameSpec, layout: Layout):
    """Decode every codeword of a frame. Returns (data, corrected) or None."""
    codec = _codec(spec)
    out = bytearray()
    corrected = 0
    bs = spec.rs_block
    for i in range(layout.n_blocks):
        block = raw[i * bs:(i + 1) * bs]
        try:
            res = codec.decode(block)
        except ReedSolomonError:
            return None
        # reedsolo >= 1.0 returns (message, message+ecc, errata positions);
        # very old versions return just the message.
        if isinstance(res, tuple):
            msg = res[0]
            if len(res) > 2 and res[2] is not None:
                corrected += len(res[2])
        else:
            msg = res
        if len(msg) != layout.data_per_block:
            return None
        out += msg
    return bytes(out), corrected


def _parse_frame_data(data: bytes, spec: FrameSpec, layout: Layout):
    """Validate header and payload CRCs. Returns (status, record_or_None)."""
    body = data[:_HEADER_BODY.size]
    (head_crc,) = _CRC.unpack_from(data, _HEADER_BODY.size)
    magic, version, kind, fid, index, total, plen = _HEADER_BODY.unpack(body)
    if magic != MAGIC or version != FORMAT_VERSION:
        return ST_BAD_HEADER, None
    if zlib.crc32(body) != head_crc:
        return ST_BAD_HEADER, None
    if kind not in (KIND_DATA, KIND_PARITY) or total < 1:
        return ST_BAD_HEADER, None
    if spec.file_id is not None and fid != spec.file_id:
        return ST_FOREIGN, None
    if spec.total_chunks is not None and total != spec.total_chunks:
        return ST_FOREIGN, None

    n_groups = -(-total // spec.parity_group)
    if kind == KIND_DATA:
        if index >= total or plen > layout.chunk_size or plen == 0:
            return ST_BAD_HEADER, None
        if index < total - 1 and plen != layout.chunk_size:
            return ST_BAD_HEADER, None
    else:
        if index >= n_groups or plen != layout.chunk_size:
            return ST_BAD_HEADER, None

    start = HEADER_SIZE
    payload = data[start:start + plen]
    (pay_crc,) = _CRC.unpack_from(data, start + plen)
    if len(payload) != plen or zlib.crc32(payload) != pay_crc:
        return ST_BAD_PAYLOAD, None

    status = ST_OK_DATA if kind == KIND_DATA else ST_OK_PARITY
    return status, (kind, index, total, payload)


def decode_frame(frame: np.ndarray, spec: FrameSpec, layout: Layout):
    """
    Decode one grayscale frame (uint8 array, shape (height, width)).

    Returns (status, corrected_symbols, record). `record` is None unless the
    frame is fully valid.
    """
    off = spec.cell // 2
    centers = frame[off::spec.cell, off::spec.cell][:layout.rows, :layout.cols]
    if centers.shape != (layout.rows, layout.cols):
        return ST_BAD_SYNC, 0, None
    if spec.black_is_one:
        bits = centers < spec.threshold
    else:
        bits = centers >= spec.threshold

    # 1. sync pattern + margin
    mism = np.count_nonzero(bits[layout.sync_mask] != layout.sync_expect_flat)
    if mism > layout.sync_limit:
        return ST_BAD_SYNC, 0, None

    # 2. data cells -> bytes
    flat = bits[layout.r0:layout.r1, layout.c0:layout.c1].ravel()
    raw = np.packbits(flat[:layout.frame_bytes * 8]).tobytes()

    # 3. Reed-Solomon
    res = _rs_decode_frame(raw, spec, layout)
    if res is None:
        return ST_BAD_RS, 0, None
    data, corrected = res

    # 4. header CRC, payload CRC
    status, record = _parse_frame_data(data, spec, layout)
    return status, corrected, record


# --------------------------------------------------------------------------
# Worker side
# --------------------------------------------------------------------------

_W: dict = {}


def _init_worker(spec, ffmpeg, video_path, frame_dur, start_time):
    _W["spec"] = spec
    _W["layout"] = build_layout(spec)
    _W["ffmpeg"] = ffmpeg
    _W["video"] = video_path
    _W["frame_dur"] = frame_dur
    _W["start_time"] = start_time


def _drain(stream, sink):
    try:
        for line in iter(stream.readline, b""):
            sink.append(line)
    except Exception:
        pass


def _run_range(task, on_frame=None):
    """Decode frames [lo, hi) of the video, streamed from one ffmpeg process."""
    task_id, lo, hi = task
    spec: FrameSpec = _W["spec"]
    layout: Layout = _W["layout"]
    count = hi - lo
    frame_bytes = spec.width * spec.height

    cmd = [_W["ffmpeg"], "-v", "error", "-nostdin"]
    if lo > 0:
        # Seek to half a frame before frame `lo` so that exactly frame `lo`
        # is the first one kept (ffmpeg seeks accurately when transcoding).
        t = _W["start_time"] + (lo - 0.5) * _W["frame_dur"]
        cmd += ["-ss", f"{t:.6f}"]
    cmd += [
        "-i", _W["video"],
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-frames:v", str(count),
        "-fps_mode", "passthrough",  # never duplicate or drop frames
        "-pix_fmt", "gray",
        "-f", "rawvideo", "-",
    ]

    statuses = bytearray(count)
    corrected = [0] * count
    records: List[Record] = []
    frames_read = 0
    err_lines: collections.deque = collections.deque(maxlen=20)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        bufsize=0,
    )
    drainer = threading.Thread(target=_drain, args=(proc.stderr, err_lines), daemon=True)
    drainer.start()
    try:
        stdout = proc.stdout
        while frames_read < count:
            buf = _read_exact(stdout, frame_bytes)
            if buf is None:
                break
            arr = np.frombuffer(buf, dtype=np.uint8).reshape(spec.height, spec.width)
            st, corr, rec = decode_frame(arr, spec, layout)
            statuses[frames_read] = st
            corrected[frames_read] = corr
            if rec is not None:
                records.append(rec)
            frames_read += 1
            if on_frame is not None:
                on_frame(frames_read)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        drainer.join(timeout=5)

    error = None
    if frames_read < count and proc.returncode not in (0, None):
        tail = b"".join(err_lines).decode("utf-8", "replace").strip()
        error = f"ffmpeg exited with code {proc.returncode}: {tail[-500:]}"

    return {
        "task": task_id,
        "lo": lo,
        "hi": hi,
        "statuses": bytes(statuses),
        "corrected": corrected,
        "records": records,
        "frames_read": frames_read,
        "error": error,
    }


def _read_exact(stream, n: int) -> Optional[bytes]:
    """Read exactly n bytes from an unbuffered pipe, or None at early EOF."""
    chunks = []
    got = 0
    while got < n:
        part = stream.read(n - got)
        if not part:
            return None
        chunks.append(part)
        got += len(part)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _decode_range(task):  # pool entry point (must be module level)
    return _run_range(task)


# --------------------------------------------------------------------------
# Parent side
# --------------------------------------------------------------------------


@dataclass
class ParallelResult:
    statuses: bytearray  # one status code per frame
    corrected: List[int]  # RS symbols corrected per frame
    records: List[Record]  # every fully valid chunk found (may repeat)
    frames_read: int
    short_tasks: int  # ranges that ended before their last frame


def split_ranges(
    total_frames: int,
    workers: int,
    tasks_per_worker: int = 4,
    min_task: int = 16,
    max_task: int = 256,
) -> List[Tuple[int, int]]:
    """Cut [0, total_frames) into contiguous (lo, hi) ranges."""
    if total_frames <= 0:
        return []
    size = -(-total_frames // max(1, workers * tasks_per_worker))
    size = max(min_task, min(max_task, size))
    return [(lo, min(lo + size, total_frames)) for lo in range(0, total_frames, size)]


def decode_frames_parallel(
    video_path: str,
    spec: FrameSpec,
    total_frames: int,
    *,
    ffmpeg: str = "ffmpeg",
    frame_rate: Optional[float] = None,
    start_time: float = 0.0,
    workers: Optional[int] = None,
    progress: Optional[ProgressCallback] = None,
) -> ParallelResult:
    """
    Decode `total_frames` frames of `video_path` using a pool of processes
    (default: one per logical CPU core, at most 61 for Windows' sake).

    Each task streams its frame range from its own ffmpeg process. Progress is
    reported as progress("decode", frames_done, total_frames, info).
    """
    build_layout(spec)  # fail fast on bad settings, in the parent process

    logical = os.cpu_count() or 1
    workers = max(1, min(workers or logical, 61))
    # Without a frame rate we cannot seek, so read the file in one pass.
    ranges = (
        split_ranges(total_frames, workers)
        if frame_rate
        else ([(0, total_frames)] if total_frames > 0 else [])
    )
    tasks = [(i, lo, hi) for i, (lo, hi) in enumerate(ranges)]
    frame_dur = (1.0 / frame_rate) if frame_rate else 0.0

    statuses = bytearray(total_frames)
    corrected = [0] * total_frames
    records: List[Record] = []
    state = {"done": 0, "read": 0, "short": 0}
    tally: collections.Counter = collections.Counter()

    def snapshot() -> dict:
        info = {STATUS_NAMES[k]: v for k, v in tally.items()}
        info["frames_read"] = state["read"]
        return info

    def absorb(res: dict) -> None:
        if res["error"]:
            raise RuntimeError(res["error"])
        lo, n = res["lo"], res["hi"] - res["lo"]
        statuses[lo:lo + n] = res["statuses"]
        corrected[lo:lo + n] = res["corrected"]
        records.extend(res["records"])
        state["read"] += res["frames_read"]
        if res["frames_read"] < n:
            state["short"] += 1
        for code in res["statuses"]:
            tally[code] += 1
        state["done"] += n

    if progress:
        progress("decode", 0, total_frames, snapshot())

    init_args = (spec, ffmpeg, video_path, frame_dur, start_time)

    if len(tasks) <= 1 or workers == 1:
        # In-process path: small videos, or a single worker.
        _init_worker(*init_args)
        for task in tasks:
            base = state["done"]

            def on_frame(k, base=base):
                if progress and (k % 25 == 0):
                    progress("decode", base + k, total_frames, snapshot())

            absorb(_run_range(task, on_frame))
            if progress:
                progress("decode", state["done"], total_frames, snapshot())
    else:
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(
            processes=min(workers, len(tasks)),
            initializer=_init_worker,
            initargs=init_args,
        ) as pool:
            for res in pool.imap_unordered(_decode_range, tasks):
                absorb(res)
                if progress:
                    progress("decode", state["done"], total_frames, snapshot())

    return ParallelResult(
        statuses=statuses,
        corrected=corrected,
        records=records,
        frames_read=state["read"],
        short_tasks=state["short"],
    )
