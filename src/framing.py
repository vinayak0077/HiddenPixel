"""framing.py - Video Vault: turn one byte stream into frame payloads (encoder side).

The on-video chunk format is defined by the DECODER (parallel.py). This module imports
its constants and layout instead of repeating them, so the two sides cannot drift apart.

    stream  ->  data chunks of `chunk_size` bytes (the last one may be shorter)
            ->  one XOR parity chunk after every group of `parity_group` data chunks
            ->  frame data  = header(26) + payload + payload CRC-32(4), zero padded
            ->  Reed-Solomon, one codeword per `rs_block` bytes
            ->  bytes ready for render.render_frame_bytes()

Header (big endian, see parallel.py):  magic "VV", version, kind (0 data / 1 parity),
file id (8 bytes), index (data: chunk number, parity: group number), total data chunks,
payload length, header CRC-32.

Run `python framing.py --selftest` for a check that needs no video and no ffmpeg.
"""

from __future__ import annotations

import sys
import zlib
from typing import Iterator, Optional

import numpy as np
from reedsolo import RSCodec

import parallel as P
import render


class FramingError(Exception):
    pass


def _layout(spec: Optional[P.FrameSpec]):
    spec = spec or P.FrameSpec()
    layout = P.build_layout(spec)
    if render.FRAME_CAPACITY_BYTES < layout.n_blocks * spec.rs_block:
        raise FramingError("render.py frame capacity is smaller than the decoder expects")
    return spec, layout


def chunk_size(spec: Optional[P.FrameSpec] = None) -> int:
    """Payload bytes carried by one full data chunk."""
    return _layout(spec)[1].chunk_size


def chunk_counts(stream_len: int, spec: Optional[P.FrameSpec] = None) -> tuple[int, int]:
    """(data chunks, parity chunks) needed for a stream of `stream_len` bytes."""
    spec, layout = _layout(spec)
    total = -(-stream_len // layout.chunk_size)
    return total, -(-total // spec.parity_group)


def frame_count(stream_len: int, spec: Optional[P.FrameSpec] = None) -> int:
    total, groups = chunk_counts(stream_len, spec)
    return total + groups


def _frame_data(kind: int, file_id: bytes, index: int, total: int, payload: bytes,
                layout: P.Layout) -> bytes:
    body = P._HEADER_BODY.pack(P.MAGIC, P.FORMAT_VERSION, kind, file_id, index, total,
                               len(payload))
    data = (body + P._CRC.pack(zlib.crc32(body)) + payload + P._CRC.pack(zlib.crc32(payload)))
    if len(data) > layout.frame_data:
        raise FramingError("chunk does not fit in one frame")
    return data.ljust(layout.frame_data, b"\x00")


def _rs_encode(data: bytes, codec: RSCodec, spec: P.FrameSpec, layout: P.Layout) -> bytes:
    k = layout.data_per_block
    out = bytearray()
    for i in range(layout.n_blocks):
        out += codec.encode(data[i * k:(i + 1) * k])
    return bytes(out)


def build_frames(stream: bytes, file_id: bytes,
                 spec: Optional[P.FrameSpec] = None) -> Iterator[bytes]:
    """Yield one coded frame payload per frame: each group's data chunks, then its parity."""
    if len(file_id) != 8:
        raise FramingError("file_id must be 8 bytes")
    if not stream:
        raise FramingError("nothing to encode")
    spec, layout = _layout(spec)
    cs = layout.chunk_size
    total = -(-len(stream) // cs)
    n_groups = -(-total // spec.parity_group)
    codec = RSCodec(spec.rs_nsym, nsize=spec.rs_block)

    for g in range(n_groups):
        lo, hi = g * spec.parity_group, min((g + 1) * spec.parity_group, total)
        parity = np.zeros(cs, dtype=np.uint8)
        for i in range(lo, hi):
            payload = stream[i * cs:(i + 1) * cs]
            part = np.frombuffer(payload, dtype=np.uint8)
            parity[:len(part)] ^= part
            yield _rs_encode(_frame_data(P.KIND_DATA, file_id, i, total, payload, layout),
                             codec, spec, layout)
        yield _rs_encode(_frame_data(P.KIND_PARITY, file_id, g, total, parity.tobytes(), layout),
                         codec, spec, layout)


# ------------------------------------------------------------------ self test
def _selftest() -> None:
    import os

    spec, layout = _layout(None)
    print(f"chunk_size {layout.chunk_size} bytes, frame_data {layout.frame_data}, "
          f"{layout.n_blocks} RS blocks per frame, group {spec.parity_group}")
    stream = os.urandom(layout.chunk_size * 22 + 123)  # 23 chunks: 2 groups, short last chunk
    fid = os.urandom(8)
    frames = list(build_frames(stream, fid, spec))
    total, groups = chunk_counts(len(stream), spec)
    assert (total, groups) == (23, 2) and len(frames) == frame_count(len(stream)) == 25

    got_data, got_parity = {}, {}
    for payload in frames:
        grid = render.render_frame(payload)                       # to pixels...
        status, _, rec = P.decode_frame(grid, spec, layout)       # ...and back, with the real decoder
        assert status in (P.ST_OK_DATA, P.ST_OK_PARITY), P.STATUS_NAMES[status]
        kind, index, tot, data = rec
        assert tot == total
        (got_data if kind == P.KIND_DATA else got_parity)[index] = data
    assert b"".join(got_data[i] for i in range(total)) == stream
    assert sorted(got_parity) == [0, 1]
    print("framing.py self-test passed (render -> real decoder round trip)")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        print(__doc__)
