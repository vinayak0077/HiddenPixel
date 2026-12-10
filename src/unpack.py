#!/usr/bin/env python3
"""Video Vault - unpack.py (Step 2)

chunks -> age decrypt -> zstd decompress (unless uncompressed) -> tar extract into a
staging folder inside work/ -> verify SHA-256 against the metadata.

This module NEVER moves files to an output location. On success it returns the
staging folder; the caller decides what to do next. On any failure the staging
folder is deleted.

Library use:
    from unpack import unpack
    res = unpack(chunks, passphrase, metadata)      # res.staging_dir

CLI (testing; CHUNK_DIR holds chunk_*.bin + metadata.json from pack.py):
    python unpack.py CHUNK_DIR [--no-compress] [--work-dir DIR]
                     [--passphrase-stdin | --passphrase-fd N]

The passphrase is never put on a command line, never logged, never written to disk
(see pack.py for how it reaches age).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from pack import (
    HASH_SCHEME,
    PipelineError,
    Proc,
    ZSTD_BIN,
    age_env,
    check_age_tools,
    check_passphrase,
    describe_failures,
    ensure_work_dir,
    find_tool,
    hash_entries,
    kill_all,
    read_passphrase,
    scan_tree,
    scrub,
)

log = logging.getLogger("videovault.unpack")

STAGING_PREFIX = "staging_"


class UnpackError(PipelineError):
    pass


class HashMismatchError(UnpackError):
    pass


@dataclass
class UnpackResult:
    staging_dir: Path
    sha256: str
    file_count: int
    dir_count: int
    total_bytes: int


# --------------------------------------------------------------------------- staging
def cleanup_staging(path, work_dir: Optional[Path] = None) -> bool:
    """Delete a staging folder, but only one this module created inside work/."""
    work = (Path(work_dir) if work_dir else ensure_work_dir(None)).resolve()
    p = Path(path).resolve()
    if p.parent != work or not p.name.startswith(STAGING_PREFIX) or not p.is_dir():
        return False
    shutil.rmtree(p, ignore_errors=True)
    return True


def _safe_dest(root: Path, name: str) -> Path:
    n = name.replace("\\", "/")
    parts = [p for p in n.split("/") if p not in ("", ".")]
    bad = (not parts or n.startswith("/") or
           any(p == ".." or (os.name == "nt" and ":" in p) for p in parts))
    if bad:
        raise UnpackError(f"Unsafe path in archive: {name!r}")
    dest = root.joinpath(*parts)
    resolved = dest.resolve()
    if resolved != root and root not in resolved.parents:
        raise UnpackError(f"Unsafe path in archive: {name!r}")
    return dest


def _extract_tar_stream(stream, staging: Path) -> None:
    root = staging.resolve()
    with tarfile.open(fileobj=stream, mode="r|") as tf:
        for m in tf:
            dest = _safe_dest(root, m.name)
            if m.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif m.isreg():
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                with open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                try:
                    os.utime(dest, (m.mtime, m.mtime))
                except OSError:
                    pass
            else:
                raise UnpackError(f"Unsupported entry type in archive: {m.name!r}")
    # drain trailing padding so upstream processes can finish
    while stream.read(1 << 20):
        pass


# --------------------------------------------------------------------------- unpack
def unpack(
    chunks,
    passphrase: str,
    metadata: dict,
    *,
    no_compress: bool = False,
    work_dir: Optional[Path] = None,
) -> UnpackResult:
    check_passphrase(passphrase)
    chunks = [bytes(c) for c in chunks]
    if not chunks:
        raise UnpackError("No chunks given.")
    expected = metadata.get("original_sha256")
    if not expected:
        raise UnpackError("Metadata has no original_sha256.")
    scheme = metadata.get("hash_scheme", HASH_SCHEME)
    if scheme != HASH_SCHEME:
        raise UnpackError(f"Unsupported hash scheme: {scheme}")

    comp = metadata.get("compression") or {}
    compressed = bool(comp.get("enabled", not no_compress))
    if no_compress and compressed and comp.get("enabled"):
        raise UnpackError("--no-compress given, but metadata says the data is compressed.")
    if no_compress:
        compressed = False
    long_window = comp.get("long_window") if compressed else None

    # trim padding on the last chunk, then check the ciphertext before decrypting
    last_len = metadata.get("last_chunk_len")
    if last_len and len(chunks[-1]) > last_len:
        chunks[-1] = chunks[-1][:last_len]
    if "chunk_count" in metadata and metadata["chunk_count"] != len(chunks):
        raise UnpackError(f"Expected {metadata['chunk_count']} chunks, got {len(chunks)}.")
    if "encrypted_sha256" in metadata:
        h = hashlib.sha256()
        total = 0
        for c in chunks:
            h.update(c)
            total += len(c)
        if h.hexdigest() != metadata["encrypted_sha256"] or total != metadata.get("encrypted_bytes", total):
            raise UnpackError("Encrypted data does not match metadata (missing or damaged chunks).")

    age = check_age_tools()
    zstd = find_tool(ZSTD_BIN) if compressed else None
    work = ensure_work_dir(work_dir)
    staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=work))

    procs: List[Proc] = []
    ferr: list = []
    ok = False
    try:
        pa = Proc([age, "-d", "-j", "batchpass"], stdin=subprocess.PIPE,
                  stdout=subprocess.PIPE, env=age_env(passphrase))
        procs.append(pa)
        if compressed:
            zcmd = [zstd, "-d", "-q", "-c"]
            if long_window:
                zcmd.append(f"--long={int(long_window)}")
            zcmd.append("-")
            pz = Proc(zcmd, stdin=pa.p.stdout, stdout=subprocess.PIPE)
            procs.append(pz)
            pa.p.stdout.close()
            reader = pz.p.stdout
        else:
            reader = pa.p.stdout

        def feeder() -> None:
            try:
                for c in chunks:
                    pa.p.stdin.write(c)
            except OSError as exc:
                ferr.append(exc)
            finally:
                try:
                    pa.p.stdin.close()
                except OSError:
                    pass

        t = threading.Thread(target=feeder, daemon=True)
        t.start()

        tar_err = None
        try:
            _extract_tar_stream(reader, staging)
        except Exception as exc:  # tarfile errors, unsafe paths, disk errors
            tar_err = exc

        if tar_err is not None:
            kill_all(procs)
        t.join()
        for pr in procs:
            pr.p.wait()

        if tar_err is not None:
            detail = scrub("; ".join(
                f"{pr.name}: {pr.stderr_text()}" for pr in procs if pr.stderr_text()), passphrase)
            msg = f"Could not decrypt/extract: {tar_err}"
            if detail:
                msg += f" ({detail})"
            raise UnpackError(msg) from tar_err

        failed = describe_failures(procs, passphrase)
        if failed:
            raise UnpackError(f"Pipeline failed: {failed}")
        if ferr:
            raise UnpackError(f"Feeding data failed: {ferr[0]}")

        entries = scan_tree(staging)
        actual = hash_entries(entries)
        if actual != expected:
            raise HashMismatchError("SHA-256 mismatch: extracted data does not match the original.")
        files = sum(1 for e in entries if not e.is_dir)
        if "file_count" in metadata and metadata["file_count"] != files:
            raise HashMismatchError("File count does not match metadata.")
        ok = True
        log.info("unpacked %d files into staging", files)
        return UnpackResult(
            staging_dir=staging,
            sha256=actual,
            file_count=files,
            dir_count=len(entries) - files,
            total_bytes=sum(e.size for e in entries),
        )
    except BaseException:
        kill_all(procs)
        raise
    finally:
        for pr in procs:
            pr.close()
        if not ok:
            shutil.rmtree(staging, ignore_errors=True)


# --------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Video Vault unpack: chunks -> age -> zstd -> staging")
    ap.add_argument("chunk_dir", help="folder with chunk_*.bin and metadata.json")
    ap.add_argument("--no-compress", action="store_true", help="data was packed without zstd")
    ap.add_argument("--work-dir", help="override work folder (staging is created inside it)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--passphrase-stdin", action="store_true", help="read passphrase from stdin")
    g.add_argument("--passphrase-fd", type=int, help="read passphrase from this file descriptor")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")

    d = Path(args.chunk_dir)
    try:
        meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        files = sorted(d.glob("chunk_*.bin"))
        if not files:
            raise UnpackError(f"No chunk_*.bin files in {d}")
        chunks = [f.read_bytes() for f in files]
        pw = read_passphrase(args.passphrase_stdin, args.passphrase_fd)
        res = unpack(chunks, pw, meta, no_compress=args.no_compress,
                     work_dir=Path(args.work_dir) if args.work_dir else None)
    except (PipelineError, OSError, json.JSONDecodeError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    finally:
        pw = None

    print(f"OK - SHA-256 verified: {res.sha256}")
    print(f"files: {res.file_count}  folders: {res.dir_count}  bytes: {res.total_bytes}")
    print(f"staging folder (nothing moved to an output location): {res.staging_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
