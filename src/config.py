"""Video Vault settings. Every tunable lives here; nothing else hard-codes them.

Changing any FRAME_*/CELL_*/RS_*/PARITY_* value changes the on-video format, so
bump FORMAT_VERSION and store the values in manifest.json (see as_manifest_dict).
"""

from pathlib import Path

FORMAT_VERSION = 1
MAGIC = b"VV"

# --- Project paths --------------------------------------------------------
# config.py lives in src/, so the project root is two levels up.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPLOADS_LOG_PATH = PROJECT_ROOT / "uploads_log.json"   # data file, not packaged

# --- In-app viewer ---------------------------------------------------------
VIEWER_IN_APP_MAX_BYTES = 400 * 1024 * 1024        # smaller restores stay in the app
VIEWER_TEXT_PREVIEW_BYTES = 1024 * 1024
VIEWER_IMAGE_PREVIEW_BYTES = 20 * 1024 * 1024
VIEWER_TTL_SECONDS = 3600                          # unused in-app items expire
VIEWER_DIR = PROJECT_ROOT / "work" / "viewer"

# --- Frame geometry -------------------------------------------------------
FRAME_WIDTH = 1920
FRAME_HEIGHT = 1080
CELL_SIZE = 8                      # each cell is CELL_SIZE x CELL_SIZE pixels
MARGIN_CELLS = 1                   # blank (white, 0) border around the grid
BLACK_BIT = 1                      # black cell = 1, white cell = 0

GRID_COLS = FRAME_WIDTH // CELL_SIZE    # 240
GRID_ROWS = FRAME_HEIGHT // CELL_SIZE   # 135

# --- Sync pattern ---------------------------------------------------------
# Rows of cells at the top of the interior (just inside the margin). A
# checkerboard lets the decoder find the grid origin and cell pitch, and
# reject frames that are blank or badly scaled. Strings of '0'/'1'.
INTERIOR_COLS = GRID_COLS - 2 * MARGIN_CELLS
SYNC_PATTERN = (
    ("10" * INTERIOR_COLS)[:INTERIOR_COLS],
    ("01" * INTERIOR_COLS)[:INTERIOR_COLS],
)
SYNC_ROWS = len(SYNC_PATTERN)

# --- Data area ------------------------------------------------------------
DATA_COLS = INTERIOR_COLS
DATA_ROWS = GRID_ROWS - 2 * MARGIN_CELLS - SYNC_ROWS
DATA_CELLS = DATA_COLS * DATA_ROWS                 # 238 * 131 = 31178
FRAME_RAW_BYTES = DATA_CELLS // 8                  # 3897 bytes of cell capacity

# --- Per-frame Reed-Solomon ----------------------------------------------
RS_BLOCK_SIZE = 255                                # GF(256) codeword length
REDUNDANCY = 0.20
RS_NSYM = round(RS_BLOCK_SIZE * REDUNDANCY)        # 51 parity bytes per block
RS_DATA_PER_BLOCK = RS_BLOCK_SIZE - RS_NSYM        # 204
RS_BLOCKS_PER_FRAME = FRAME_RAW_BYTES // RS_BLOCK_SIZE   # 15
FRAME_CODED_BYTES = RS_BLOCKS_PER_FRAME * RS_BLOCK_SIZE  # 3825 (rest of frame is padding)
FRAME_DATA_BYTES = RS_BLOCKS_PER_FRAME * RS_DATA_PER_BLOCK  # 3060 = header + payload

# --- Cross-frame XOR parity ----------------------------------------------
PARITY_GROUP_N = 20                                # data chunks per parity chunk

# --- Video / compression --------------------------------------------------
FPS = 30
ZSTD_LEVEL = 3
MASTER_CODEC = "ffv1"                              # lossless master, .mkv
MASTER_PIX_FMT = "gray"
UPLOAD_CODEC = "libx264"                           # H.264 4:4:4 upload copy
UPLOAD_PIX_FMT = "yuv444p"
UPLOAD_CRF = 0                                     # CRF 0 = lossless H.264

assert CELL_SIZE * GRID_COLS == FRAME_WIDTH and CELL_SIZE * GRID_ROWS == FRAME_HEIGHT
assert FRAME_CODED_BYTES <= FRAME_RAW_BYTES
assert PARITY_GROUP_N >= 2


def as_manifest_dict():
    """Every format-defining setting, for manifest.json.

    Deliberately excludes machine-specific values such as PROJECT_ROOT and
    UPLOADS_LOG_PATH, so manifests stay identical across computers.
    """
    return {
        "format_version": FORMAT_VERSION,
        "frame_width": FRAME_WIDTH,
        "frame_height": FRAME_HEIGHT,
        "cell_size": CELL_SIZE,
        "margin_cells": MARGIN_CELLS,
        "sync_rows": SYNC_ROWS,
        "rs_block_size": RS_BLOCK_SIZE,
        "rs_nsym": RS_NSYM,
        "rs_blocks_per_frame": RS_BLOCKS_PER_FRAME,
        "frame_data_bytes": FRAME_DATA_BYTES,
        "parity_group_n": PARITY_GROUP_N,
        "fps": FPS,
        "zstd_level": ZSTD_LEVEL,
        "master_codec": MASTER_CODEC,
        "upload_codec": UPLOAD_CODEC,
        "upload_pix_fmt": UPLOAD_PIX_FMT,
    }