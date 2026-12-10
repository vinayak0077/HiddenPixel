"""render.py - Video Vault step 3a: turn frame payloads into 1920x1080 black/white frames.

Frame layout (all sizes in cells, one cell = 8x8 pixels, black = 1, white = 0).
This MUST match what parallel.py (the decoder) expects:

    grid            240 x 135 cells  (1920 x 1080 pixels)
    margin          1 cell on every side, always white
    sync rows       the first row inside the margin alternates 1,0,1,0,... (starts black);
                    the last row inside the margin alternates 0,1,0,1,... (starts white)
    data cells      everything between the two sync rows, filled in raster order
                    (left to right, top to bottom), one bit per cell, MSB first
    padding         unused data cells and short payloads are zero-padded (white)

Input to this module: "chunks", i.e. one bytes object per frame. Each bytes object is a
frame payload already built by the earlier steps (header + Reed-Solomon data, or a
cross-frame parity frame). Each payload must be at most FRAME_CAPACITY_BYTES long.

Run `python render.py --selftest` to check the layout round-trips.
"""

from __future__ import annotations

import sys
from typing import Iterable, Iterator

import numpy as np

# ---------------------------------------------------------------- constants
FRAME_W = 1920
FRAME_H = 1080
CELL = 8
GRID_W = FRAME_W // CELL  # 240
GRID_H = FRAME_H // CELL  # 135
MARGIN = 1
SYNC = 1  # sync rows: one at the top and one at the bottom of the interior


def _build_layout() -> tuple[np.ndarray, np.ndarray]:
    """Return (base_cells, data_index).

    base_cells: (GRID_H, GRID_W) uint8 with the two sync rows drawn in, rest 0.
    data_index: flat indices (raster order) of the cells that carry data bits.
    """
    base = np.zeros((GRID_H, GRID_W), dtype=np.uint8)
    top, bottom = MARGIN, GRID_H - 1 - MARGIN
    k = np.arange(GRID_W - 2 * MARGIN)
    base[top, MARGIN:GRID_W - MARGIN] = ((k % 2) == 0).astype(np.uint8)      # 1,0,1,0...
    base[bottom, MARGIN:GRID_W - MARGIN] = ((k % 2) == 1).astype(np.uint8)   # 0,1,0,1...

    mask = np.zeros((GRID_H, GRID_W), dtype=bool)
    mask[top + 1:bottom, MARGIN:GRID_W - MARGIN] = True
    return base, np.flatnonzero(mask.ravel())


_BASE_CELLS, DATA_INDEX = _build_layout()

DATA_CELLS = int(DATA_INDEX.size)            # 131 rows x 238 cols = 31178
FRAME_CAPACITY_BYTES = DATA_CELLS // 8        # 3897 bytes of payload per frame
_USED_BITS = FRAME_CAPACITY_BYTES * 8
_USED_INDEX = DATA_INDEX[:_USED_BITS]


# ---------------------------------------------------------------- rendering
def render_cells(payload: bytes) -> np.ndarray:
    """Payload -> (GRID_H, GRID_W) uint8 cell grid, 1 = black, 0 = white."""
    n = len(payload)
    if n > FRAME_CAPACITY_BYTES:
        raise ValueError(
            f"payload is {n} bytes, frame capacity is {FRAME_CAPACITY_BYTES} bytes"
        )
    buf = np.zeros(FRAME_CAPACITY_BYTES, dtype=np.uint8)  # zero padding
    if n:
        buf[:n] = np.frombuffer(payload, dtype=np.uint8)
    bits = np.unpackbits(buf)  # MSB first

    cells = _BASE_CELLS.ravel().copy()
    cells[_USED_INDEX] = bits
    return cells.reshape(GRID_H, GRID_W)


def cells_to_frame(cells: np.ndarray) -> np.ndarray:
    """Cell grid -> (1080, 1920) uint8 frame. Black (1) -> 0, white (0) -> 255."""
    pix = (1 - cells).astype(np.uint8) * 255
    pix = np.repeat(np.repeat(pix, CELL, axis=0), CELL, axis=1)
    return np.ascontiguousarray(pix)


def render_frame(payload: bytes) -> np.ndarray:
    """One payload -> one (1080, 1920) uint8 grayscale frame."""
    return cells_to_frame(render_cells(payload))


def render_frame_bytes(payload: bytes) -> bytes:
    """Same as render_frame but returns raw bytes ready for ffmpeg's stdin."""
    return render_frame(payload).tobytes()


def iter_frames(chunks: Iterable[bytes]) -> Iterator[np.ndarray]:
    """Yield one frame per chunk, in order. The last frame is zero-padded
    automatically if its payload is short."""
    for chunk in chunks:
        yield render_frame(chunk)


# ---------------------------------------------------------------- reading back
def frame_to_cells(frame: np.ndarray) -> np.ndarray:
    """(1080, 1920) frame -> cell grid, sampling the mean of each 8x8 cell.
    A cell is black (1) when its mean is below mid-grey."""
    if frame.shape != (FRAME_H, FRAME_W):
        raise ValueError(f"expected {(FRAME_H, FRAME_W)}, got {frame.shape}")
    blocks = frame.reshape(GRID_H, CELL, GRID_W, CELL).mean(axis=(1, 3))
    return (blocks < 128).astype(np.uint8)


def cells_to_payload(cells: np.ndarray) -> bytes:
    """Cell grid -> FRAME_CAPACITY_BYTES of payload (padding included)."""
    bits = cells.ravel()[_USED_INDEX]
    return np.packbits(bits).tobytes()


def sync_ok(cells: np.ndarray) -> bool:
    """True when the margin and both sync rows match the fixed layout."""
    mask = np.ones((GRID_H, GRID_W), dtype=bool)
    mask[MARGIN:GRID_H - MARGIN, MARGIN:GRID_W - MARGIN] = False
    if cells[mask].any():
        return False
    for r in (MARGIN, GRID_H - 1 - MARGIN):
        if not np.array_equal(cells[r, MARGIN:GRID_W - MARGIN],
                              _BASE_CELLS[r, MARGIN:GRID_W - MARGIN]):
            return False
    return True


# ---------------------------------------------------------------- self test
def _selftest() -> None:
    rng = np.random.default_rng(1)
    print(f"grid {GRID_W}x{GRID_H} cells, data cells {DATA_CELLS}, "
          f"capacity {FRAME_CAPACITY_BYTES} bytes/frame")

    full = rng.integers(0, 256, FRAME_CAPACITY_BYTES, dtype=np.uint8).tobytes()
    short = b"hello video vault"

    for name, payload in (("full", full), ("short", short), ("empty", b"")):
        frame = render_frame(payload)
        assert frame.shape == (FRAME_H, FRAME_W) and frame.dtype == np.uint8
        assert set(np.unique(frame)) <= {0, 255}
        cells = frame_to_cells(frame)
        assert sync_ok(cells), f"{name}: sync/margin mismatch"
        back = cells_to_payload(cells)
        assert back[:len(payload)] == payload, f"{name}: payload mismatch"
        assert not any(back[len(payload):]), f"{name}: padding not zero"
        print(f"  {name}: ok")

    try:
        render_frame(b"x" * (FRAME_CAPACITY_BYTES + 1))
    except ValueError:
        print("  oversize payload rejected: ok")
    else:
        raise AssertionError("oversize payload was accepted")
    print("render.py self-test passed")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        print(__doc__)
