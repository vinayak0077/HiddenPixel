"""pipeline.py - Video Vault: the whole LOCAL encode / decode pipeline.

    encode:  inputs -> pack (tar, zstd, age, chunks) -> encrypted envelope -> framing
             (chunks, Reed-Solomon, XOR parity) -> ffmpeg (FFV1 master + H.264 upload copy)
             -> manifest.json

    decode:  video -> frames -> Reed-Solomon / parity rebuild -> stream -> envelope ->
             unpack (age, zstd, tar, SHA-256 check) -> output folder

The video is self-contained: the stream carried in the frames starts with a small ENVELOPE
holding the pack metadata (original SHA-256, compression settings, sizes). The envelope is
age-encrypted with the same passphrase, so nothing about the content is readable in the
video, and a video downloaded from anywhere can be restored without manifest.json.

    stream = b"VVENV001" + u32 envelope_length + age(envelope JSON) + age(tar[.zst]) bytes

Hard rules kept here: nothing is written to the output folder unless the SHA-256 check
passed; the passphrase only goes to age through its environment (never argv, never disk).
Data loss is REPORTED (ok=False, missing_chunks) instead of raised.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence

import config
import framing
import pack as pack_mod
import parallel as P
import unpack as unpack_mod
from decode_video import DecodeError, decode_video, load_manifest
from encode_video import EncodeSettings, encode_chunks_to_video

ENV_MAGIC = b"VVENV001"
ENV_VERSION = 1
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# progress(stage, done, total)
Progress = Callable[[str, int, int], None]


class PipelineFailure(pack_mod.PipelineError):
    """A reportable failure (decode reports these instead of raising)."""


@dataclass
class EncodeOutput:
    master_path: Path
    upload_path: Path
    manifest_path: Path
    file_id: str
    frame_count: int
    original_sha256: str


@dataclass
class DecodeOutput:
    ok: bool
    message: str = ""
    missing_chunks: List[int] = field(default_factory=list)
    output_dir: Optional[Path] = None
    files: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- tools
def _resolve_ffmpeg() -> str:
    ffmpeg = pack_mod.find_tool("ffmpeg")
    os.environ["VIDEO_VAULT_FFMPEG"] = ffmpeg   # decode_video.find_tool reads this
    return ffmpeg


# --------------------------------------------------------------------------- envelope
def _age(mode: str, data: bytes, passphrase: str) -> bytes:
    """Run age (-e or -d) with the batchpass plugin on a small blob held in memory."""
    age = pack_mod.check_age_tools()
    proc = subprocess.run([age, mode, "-j", "batchpass"], input=data, capture_output=True,
                          env=pack_mod.age_env(passphrase), creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        err = pack_mod.scrub(proc.stderr.decode("utf-8", "replace").strip(), passphrase)
        raise PipelineFailure(err or "age failed")
    return proc.stdout


def make_envelope(metadata: dict, passphrase: str) -> bytes:
    body = dict(metadata, envelope_version=ENV_VERSION)
    blob = _age("-e", json.dumps(body, sort_keys=True).encode("utf-8"), passphrase)
    return ENV_MAGIC + struct.pack(">I", len(blob)) + blob


def read_envelope(stream: bytes, passphrase: str) -> tuple[dict, int]:
    """Return (metadata, offset where the packed data starts)."""
    if stream[:len(ENV_MAGIC)] != ENV_MAGIC:
        raise PipelineFailure("This video does not contain a Video Vault stream.")
    head = len(ENV_MAGIC) + 4
    if len(stream) < head:
        raise PipelineFailure("Stream is truncated.")
    (n,) = struct.unpack(">I", stream[len(ENV_MAGIC):head])
    blob = stream[head:head + n]
    if len(blob) != n:
        raise PipelineFailure("Stream is truncated.")
    try:
        meta = json.loads(_age("-d", blob, passphrase))
    except PipelineFailure:
        raise PipelineFailure("Wrong passphrase, or the data is damaged.") from None
    except ValueError:      # decrypted, but not valid JSON
        raise PipelineFailure("The envelope is damaged.") from None
    if not isinstance(meta, dict):
        raise PipelineFailure("The envelope is damaged.")
    if meta.get("envelope_version") != ENV_VERSION:
        raise PipelineFailure("Unsupported envelope version.")
    return meta, head + n


def _env_int(meta: dict, key: str, lo: int, hi: int) -> int:
    """Read a whole number from the (untrusted) envelope and range-check it."""
    value = meta.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PipelineFailure(f"Envelope field {key} is missing or not a whole number.")
    if not lo <= value <= hi:
        raise PipelineFailure(f"Envelope field {key} is out of range.")
    return value


_MAX_PACKED_CHUNKS = 1_000_000

# --------------------------------------------------------------------------- encode
def encode(
    inputs: Sequence,
    output_dir,
    passphrase: str,
    compress: bool = True,
    upload_mode: str = "manual",
    *,
    long_window: bool = False,
    settings: Optional[EncodeSettings] = None,
    progress: Optional[Progress] = None,
) -> EncodeOutput:
    """Encode files / folders / a zip into a lossless master video + upload copy + manifest."""
    if upload_mode != "manual":
        raise pack_mod.PipelineError(
            f"upload_mode {upload_mode!r} is not available yet; only 'manual' is.")
    report = progress or (lambda stage, done, total: None)
    ffmpeg = _resolve_ffmpeg()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="vv_work_", dir=out_dir))
    try:
        # 1. tar -> zstd -> age -> chunks
        packed = pack_mod.pack([Path(p) for p in inputs], passphrase, compress=compress,
                               long_window=long_window, work_dir=work, expand_zip=False,
                               progress=lambda d, t: report("packing", d, t))
        # 2. one stream: encrypted envelope + the packed chunks
        stream = make_envelope(packed.metadata, passphrase) + b"".join(packed.chunks)
        original_sha256 = packed.original_sha256
        packed = None

        # 3. frames: chunks + Reed-Solomon + XOR parity
        spec = P.FrameSpec()
        file_id = os.urandom(8)
        total, groups = framing.chunk_counts(len(stream), spec)
        n_frames = total + groups
        frames = framing.build_frames(stream, file_id, spec)

        # 4. ffmpeg: FFV1 master + H.264 upload copy + manifest.json
        s = settings or EncodeSettings(fps=float(config.FPS))
        s.ffmpeg_path = ffmpeg
        pipeline_settings = {
            "upload_mode": upload_mode,
            "rs_block": spec.rs_block,
            "rs_nsym": spec.rs_nsym,
            "parity_group": spec.parity_group,
            "chunk_size": framing.chunk_size(spec),
            "total_chunks": total,
            "parity_chunks": groups,
            "payload_bytes": len(stream),
            "stream_format": "vv-envelope-v1",
        }
        res = encode_chunks_to_video(
            frames, out_dir, file_id.hex(), original_sha256,
            settings=s, pipeline_settings=pipeline_settings, total_frames=n_frames,
            progress_callback=lambda d, t, st: report(st, d, t or n_frames),
        )
        return EncodeOutput(Path(res.master_path), Path(res.upload_path),
                            Path(res.manifest_path), file_id.hex(), res.frame_count,
                            res.manifest["original_sha256"])
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- decode
# decode_video reports "probe" / "decode" / "done"; app.py only maps stage names it knows.
# Without this, the frame loop shows no progress and decode_video's "done" would mark the
# dashboard's final "save" task complete before decryption has even started.
_DECODE_STAGE = {"probe": "reading video", "decode": "sampling cells", "done": "parity recovery"}

def _find_manifest(source: Path, manifest_path) -> Optional[Path]:
    if manifest_path:
        return Path(manifest_path)
    for suffix in (".master.mkv", ".upload.mp4"):
        if source.name.endswith(suffix):
            cand = source.with_name(source.name[:-len(suffix)] + ".manifest.json")
            if cand.is_file():
                return cand
    return None


def decode(
    source,
    output_dir,
    passphrase: str,
    manifest_path=None,
    *,
    progress: Optional[Progress] = None,
) -> DecodeOutput:
    """Restore the original files from a video. Writes to output_dir only after the
    SHA-256 of everything has been verified."""
    source = Path(source)
    out = Path(output_dir)
    report = progress or (lambda stage, done, total: None)
    work: Optional[Path] = None
    try:
        _resolve_ffmpeg()
        mp = _find_manifest(source, manifest_path)
        manifest = load_manifest(str(mp)) if mp else {}

        # 1. video -> chunks (Reed-Solomon, then XOR-parity rebuild)
        try:
            res = decode_video(str(source), manifest,
                               progress=lambda st, d, t, info: report(_DECODE_STAGE.get(st, st), d, t))
        except DecodeError as exc:
            return DecodeOutput(False, f"Could not read the video: {exc}")
        warnings = list(res.warnings)
        if not res.complete:
            n = len(res.unrecoverable)
            return DecodeOutput(
                False, f"{n} chunk(s) are damaged beyond repair; nothing was written.",
                missing_chunks=list(res.unrecoverable), warnings=warnings)

        # 2. stream -> envelope -> packed chunks
        stream = b"".join(res.ordered_chunks())
        meta, off = read_envelope(stream, passphrase)
        enc_bytes = _env_int(meta, "encrypted_bytes", 1, len(stream))
        size = _env_int(meta, "chunk_payload_size", 1, 2**31)   # may exceed enc_bytes (one short chunk)
        if -(-enc_bytes // size) > _MAX_PACKED_CHUNKS:
            raise PipelineFailure("Envelope field chunk_payload_size is out of range.")
        if "long_window" in meta:
            lw = meta["long_window"]
            if lw is not True and lw is not False:
                _env_int(meta, "long_window", 10, 31)   # a window log, not a flag
        cipher = stream[off:off + enc_bytes]
        if len(cipher) != enc_bytes:
            return DecodeOutput(False, "Recovered data is shorter than expected.",
                                warnings=warnings)
        chunks = [cipher[i:i + size] for i in range(0, len(cipher), size)]

        # 3. age -> zstd -> tar -> staging, SHA-256 verified inside unpack()
        base = out.parent if out.parent.is_dir() else None
        work = Path(tempfile.mkdtemp(prefix="vv_work_", dir=base))
        report("unpacking", 0, 1)
        un = unpack_mod.unpack(chunks, passphrase, meta, work_dir=work)

        # 4. only now touch the output folder
        items = sorted(un.staging_dir.iterdir())
        clash = [p.name for p in items if (out / p.name).exists()]
        if clash:
            return DecodeOutput(False, "Output already contains: " + ", ".join(clash)
                                + ". Nothing was written.", warnings=warnings)
        out.mkdir(parents=True, exist_ok=True)
        for p in items:
            shutil.move(str(p), str(out / p.name))
        report("done", 1, 1)
        return DecodeOutput(True, f"Restored {un.file_count} file(s), SHA-256 verified.",
                            output_dir=out, files=[p.name for p in items], warnings=warnings)
    except pack_mod.PipelineError as exc:   # tools missing, wrong passphrase, hash mismatch...
        return DecodeOutput(False, pack_mod.scrub(str(exc), passphrase))
    except (DecodeError, KeyError, ValueError, TypeError, OSError, OverflowError,
            IndexError, json.JSONDecodeError) as exc:
        # bad manifest / damaged envelope / disk problems: report, never kill the worker thread
        detail = pack_mod.scrub(str(exc), passphrase)
        return DecodeOutput(False, f"Decoding failed ({type(exc).__name__}): {detail}"[:400]
                            + ". Nothing was written.")
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
