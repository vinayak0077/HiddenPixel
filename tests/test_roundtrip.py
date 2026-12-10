"""Round-trip and damage tests for Video Vault (Option A, local files only).

Run from the project root:   pytest tests\\test_roundtrip.py -v

Facts these tests rely on (from pipeline.py):
  * pipeline.encode() raises on failure.
  * pipeline.decode() never raises for data problems; it returns DecodeOutput with
    ok=False, a message, and missing_chunks, and writes nothing in that case.

Damage tests decode the lossless master to raw frames with bin\\ffmpeg.exe, change
some frames, and re-encode to a new lossless FFV1 file. Production code is untouched.
Frames are 1920x1080, 8-bit gray, 8x8-pixel cells (240 x 135 cells).

Passphrases are generated at run time and never printed or stored.
"""
import hashlib
import json
import secrets
import subprocess
import zipfile
from pathlib import Path

import numpy as np
import pytest

import pack
from video_vault import pipeline

FRAME_W, FRAME_H, CELL = 1920, 1080, 8
FRAME_BYTES = FRAME_W * FRAME_H
DROP = "drop"


# ------------------------------------------------------------------ helpers
def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def tree_hashes(entries) -> dict:
    """{name-or-relative-path: sha256} for files and folders, keyed the way
    the decoder restores them (a folder keeps its own name)."""
    out = {}
    for p in map(Path, entries):
        if p.is_dir():
            for f in p.rglob("*"):
                if f.is_file():
                    out[(Path(p.name) / f.relative_to(p)).as_posix()] = sha(f)
        else:
            out[p.name] = sha(p)
    return out


def out_hashes(out_dir: Path) -> dict:
    if not out_dir.exists():
        return {}
    return {f.relative_to(out_dir).as_posix(): sha(f)
            for f in out_dir.rglob("*") if f.is_file()}


def files_under(d: Path) -> list:
    return [p for p in d.rglob("*") if p.is_file()] if d.exists() else []


def _read_exact(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            break
        buf += part
    return bytes(buf)


def flip_cells(frame: np.ndarray, fraction: float, seed: int) -> np.ndarray:
    """Invert a random fraction of interior 8x8 cells (mild damage Reed-Solomon can fix)."""
    rng = np.random.default_rng(seed)
    cells = frame.reshape(FRAME_H // CELL, CELL, FRAME_W // CELL, CELL)
    n = int(fraction * (FRAME_H // CELL) * (FRAME_W // CELL))
    rows = rng.integers(3, FRAME_H // CELL - 3, n)
    cols = rng.integers(3, FRAME_W // CELL - 3, n)
    for r, c in zip(rows, cols):
        cells[r, :, c, :] = 255 - cells[r, :, c, :]
    return frame


def invert_all(frame: np.ndarray) -> np.ndarray:
    """Destroy a frame completely."""
    return 255 - frame


def rewrite_video(src: Path, dst: Path, actions: dict) -> int:
    """Copy src to dst frame by frame. actions maps frame index -> DROP or a function
    that takes and returns the frame (a flat uint8 array of FRAME_H x FRAME_W).
    Returns the number of frames read from src."""
    ffmpeg = pack.find_tool("ffmpeg")
    reader = subprocess.Popen(
        [ffmpeg, "-v", "error", "-i", str(src), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    writer = subprocess.Popen(
        [ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
         "-s", f"{FRAME_W}x{FRAME_H}", "-framerate", "30", "-i", "-",
         "-c:v", "ffv1", "-f", "matroska", str(dst)],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    count = 0
    try:
        while True:
            raw = _read_exact(reader.stdout, FRAME_BYTES)
            if len(raw) < FRAME_BYTES:
                break
            action = actions.get(count)
            count += 1
            if action == DROP:
                continue
            if action is not None:
                frame = np.frombuffer(raw, dtype=np.uint8).copy().reshape(FRAME_H, FRAME_W)
                raw = action(frame).tobytes()
            writer.stdin.write(raw)
    finally:
        writer.stdin.close()
        reader.stdout.close()
        reader.wait()
        writer.wait()
    assert reader.returncode == 0, "ffmpeg failed reading the master"
    assert writer.returncode == 0, "ffmpeg failed writing the damaged copy"
    return count


def make_data(base: Path, kind: str):
    """Create deterministic test inputs. Returns (inputs, alt_expected) where
    alt_expected is a second acceptable restore result (used for zip only)."""
    base.mkdir(parents=True)
    rng = np.random.default_rng(1234)

    def blob(n):
        return rng.integers(0, 256, n, dtype=np.uint8).tobytes()

    text = b"video vault test line\n" * 400
    if kind in ("single_file", "no_compress"):
        f = base / "one.bin"
        f.write_bytes(blob(60_000) + text)
        return [f], None
    if kind == "multiple_files":
        a, b, c = base / "a.bin", base / "b.txt", base / "c.dat"
        a.write_bytes(blob(30_000))
        b.write_bytes(text)
        c.write_bytes(blob(5_000))
        return [a, b, c], None
    if kind == "folder":
        d = base / "myfolder"
        (d / "sub" / "deeper").mkdir(parents=True)
        (d / "top.bin").write_bytes(blob(20_000))
        (d / "sub" / "mid.txt").write_bytes(text)
        (d / "sub" / "deeper" / "low.bin").write_bytes(blob(8_000))
        return [d], None
    if kind == "zip":
        z = base / "archive.zip"
        contents = base / "zip_contents"
        contents.mkdir()
        (contents / "x.bin").write_bytes(blob(15_000))
        (contents / "y.txt").write_bytes(text)
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in contents.iterdir():
                zf.write(f, f.name)
        # the decoder may restore the zip file itself, or its contents
        alt = {f.name: sha(f) for f in contents.iterdir()}
        return [z], alt
    raise ValueError(kind)


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def passphrase() -> str:
    return secrets.token_urlsafe(24)


@pytest.fixture(scope="module")
def damage_set(tmp_path_factory, passphrase):
    """One encode shared by all damage tests (about 60 frames of random data)."""
    base = tmp_path_factory.mktemp("damage")
    src = base / "in" / "data.bin"
    src.parent.mkdir()
    src.write_bytes(np.random.default_rng(99).integers(0, 256, 200_000, dtype=np.uint8).tobytes())
    pipeline.encode([src], base / "enc", passphrase)
    return {
        "base": base,
        "master": next((base / "enc").glob("*.master.mkv")),
        "manifest": next((base / "enc").glob("*.manifest.json")),
        "hash": sha(src),
        "name": src.name,
    }


def decode_damaged(damage_set, passphrase, tag: str, actions: dict):
    """Damage the master with `actions`, decode it, return (result, out_dir, frames_read)."""
    base = damage_set["base"]
    damaged = base / f"{tag}.mkv"
    frames = rewrite_video(damage_set["master"], damaged, actions)
    assert frames >= 8, f"test video has only {frames} frames; the damage tests need more"
    out = base / f"out_{tag}"
    res = pipeline.decode(damaged, out, passphrase, damage_set["manifest"])
    return res, out, frames


# ------------------------------------------------------------------ round trips
@pytest.mark.parametrize("kind", ["single_file", "multiple_files", "folder", "zip", "no_compress"])
def test_round_trip(kind, tmp_path, passphrase):
    inputs, alt = make_data(tmp_path / "in", kind)
    expected = tree_hashes(inputs)

    pipeline.encode(inputs, tmp_path / "enc", passphrase, compress=(kind != "no_compress"))
    master = next((tmp_path / "enc").glob("*.master.mkv"))
    manifest = next((tmp_path / "enc").glob("*.manifest.json"))
    assert next((tmp_path / "enc").glob("*.upload.mp4"))

    res = pipeline.decode(master, tmp_path / "out", passphrase, manifest)
    assert res.ok, res.message
    got = out_hashes(tmp_path / "out")
    if alt is not None:
        assert got == expected, f"zip not restored byte for byte: {sorted(got)}"
    else:
        assert got == expected


# ------------------------------------------------------------------ passphrase and manifest
def test_wrong_passphrase_is_rejected_and_writes_nothing(damage_set, passphrase, tmp_path):
    res = pipeline.decode(damage_set["master"], tmp_path / "out", passphrase + "x", damage_set["manifest"])
    assert not res.ok
    assert passphrase not in res.message
    assert files_under(tmp_path / "out") == []


def test_manifest_tool_path_is_ignored(damage_set, passphrase, tmp_path):
    data = json.loads(damage_set["manifest"].read_text(encoding="utf-8"))
    bogus = "C:\\\\evil\\\\evil.exe"
    data["ffmpeg_path"] = bogus
    if isinstance(data.get("video_settings"), dict):
        data["video_settings"]["ffmpeg_path"] = bogus
    tampered = tmp_path / "tampered.manifest.json"
    tampered.write_text(json.dumps(data), encoding="utf-8")

    res = pipeline.decode(damage_set["master"], tmp_path / "out", passphrase, tampered)
    assert res.ok, res.message
    assert out_hashes(tmp_path / "out") == {damage_set["name"]: damage_set["hash"]}


def test_manifest_is_clean(damage_set):
    raw = damage_set["manifest"].read_text(encoding="utf-8")
    assert raw.count('"video_settings"') == 1
    assert "ffmpeg.exe" not in raw.lower()
    assert "passphrase" not in raw.lower() and "password" not in raw.lower()


# ------------------------------------------------------------------ damage
def _assert_restored(res, out, damage_set):
    assert res.ok, res.message
    assert out_hashes(out) == {damage_set["name"]: damage_set["hash"]}


def test_one_lightly_corrupted_frame_is_repaired(damage_set, passphrase):
    """About 0.3% of cells flipped in one frame; per-frame Reed-Solomon should fix it."""
    res, out, _ = decode_damaged(damage_set, passphrase, "light",
                                 {5: lambda f: flip_cells(f, 0.003, seed=1)})
    _assert_restored(res, out, damage_set)


def test_one_destroyed_frame_is_rebuilt_from_parity(damage_set, passphrase):
    res, out, _ = decode_damaged(damage_set, passphrase, "destroyed", {5: invert_all})
    _assert_restored(res, out, damage_set)


def test_one_dropped_frame_is_rebuilt_from_parity(damage_set, passphrase):
    res, out, _ = decode_damaged(damage_set, passphrase, "dropped", {5: DROP})
    _assert_restored(res, out, damage_set)


def test_heavy_damage_reports_missing_chunks_and_writes_nothing(damage_set, passphrase):
    """Three destroyed frames in the first parity group are more than XOR parity can rebuild."""
    res, out, _ = decode_damaged(damage_set, passphrase, "heavy",
                                 {1: invert_all, 2: invert_all, 3: invert_all})
    assert not res.ok
    assert res.missing_chunks, "expected the damaged chunks to be listed"
    assert files_under(out) == []


def test_three_dropped_frames_report_failure_and_write_nothing(damage_set, passphrase):
    res, out, _ = decode_damaged(damage_set, passphrase, "dropped3", {1: DROP, 2: DROP, 3: DROP})
    assert not res.ok
    assert files_under(out) == []
