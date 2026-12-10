#!/usr/bin/env python3
"""Video Vault - pack.py (Step 2)

input paths (file / folder / zip) -> tar -> zstd -3 [--long] -> age passphrase
encryption -> fixed-size chunks.

Library use:
    from pack import pack
    result = pack(["C:/docs", "notes.txt"], passphrase, long_window=True)
    result.chunks, result.original_sha256, result.metadata

CLI (for testing; writes chunk files + metadata.json into a folder under work/):
    python pack.py PATH [PATH ...] [--no-compress] [--long] [--out DIR]
                   [--passphrase-stdin | --passphrase-fd N]

Security notes
* The passphrase is never put on a command line, never logged, never written to
  disk. It is handed to the age child process only through that child's private
  environment (AGE_PASSPHRASE, read by age-plugin-batchpass, which ships with
  age 1.3+). Error text from child processes is scrubbed of the passphrase.
* No custom cryptography: age does all encryption.

Original SHA-256 ("vv-tree-v1"): SHA-256 over a canonical stream of the input
tree: for every entry sorted by archive name, a header (type byte, name length,
UTF-8 name, size) followed by the file bytes. It does not depend on tar
metadata, so unpack.py can re-compute it from the extracted files.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import logging
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

try:  # config.py comes from Step 1; fall back to defaults if absent.
    import config as _config  # type: ignore
except ImportError:  # pragma: no cover
    _config = None

log = logging.getLogger("videovault.pack")


def _cfg(name, default):
    return getattr(_config, name, default) if _config is not None else default


CHUNK_PAYLOAD_SIZE: int = int(_cfg("CHUNK_PAYLOAD_SIZE", 16384))
WORK_DIR: Path = Path(_cfg("WORK_DIR", Path(__file__).resolve().parent / "work"))
AGE_BIN: str = str(_cfg("AGE_BIN", "age"))
ZSTD_BIN: str = str(_cfg("ZSTD_BIN", "zstd"))
ZSTD_LEVEL = 3
LONG_WINDOW_LOG = 27  # --long=27 (128 MB window); decoder default limit allows it
HASH_SCHEME = "vv-tree-v1"
FORMAT_NAME = "videovault-pack"
FORMAT_VERSION = 1

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flash on Windows


# --------------------------------------------------------------------------- errors
class PipelineError(Exception):
    """Base error for pack/unpack."""


class ToolMissingError(PipelineError):
    pass


class PackError(PipelineError):
    pass


# --------------------------------------------------------------------------- helpers
def bundled_bin_dirs() -> List[Path]:
    """Folders searched before the system PATH, in order:
    1. bin/ next to the project root (or next to the .exe when frozen)
    2. <sys._MEIPASS>/bin when running under PyInstaller
    """
    dirs: List[Path] = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(__file__).resolve().parent.parent / "bin")
    else:
        dirs.append(Path(__file__).resolve().parent.parent / "bin")
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "bin")
    out: List[Path] = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def find_tool(name: str) -> str:
    """Locate an external tool: bundled bin folders first, then the system PATH."""
    for d in bundled_bin_dirs():
        if d.is_dir():
            found = shutil.which(name, path=str(d))  # handles .exe via PATHEXT
            if found:
                return found
    found = shutil.which(name)
    if not found:
        raise ToolMissingError(f"Required tool not found (bin folder or PATH): {name}")
    return found


def check_age_tools() -> str:
    age = find_tool(AGE_BIN)
    try:
        find_tool("age-plugin-batchpass")
    except ToolMissingError:
        raise ToolMissingError(
            "age-plugin-batchpass not found. It ships with age 1.3+ and must sit "
            "next to the age executable (same bin folder or PATH)."
        ) from None
    return age


def check_passphrase(passphrase) -> None:
    if not isinstance(passphrase, str) or not passphrase:
        raise PipelineError("Passphrase must be a non-empty string.")
    if any(c in passphrase for c in "\x00\r\n"):
        raise PipelineError("Passphrase must not contain NUL or line-break characters.")


def scrub(text: str, passphrase: Optional[str]) -> str:
    if passphrase:
        text = text.replace(passphrase, "***")
    return text


def age_env(passphrase: str) -> dict:
    """Private environment for the age child only (never argv, never disk)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGE_PASSPHRASE")}
    env["AGE_PASSPHRASE"] = passphrase
    # age finds age-plugin-batchpass through PATH, so put bundled bin folders first.
    extra = [str(d) for d in bundled_bin_dirs() if d.is_dir()]
    if extra:
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


def read_passphrase(use_stdin: bool = False, fd: Optional[int] = None, confirm: bool = False) -> str:
    """Read the passphrase from a pipe/stdin/fd, or prompt without echo."""
    if fd is not None:
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as f:
            value = f.read().rstrip("\r\n")
    elif use_stdin or not sys.stdin.isatty():
        value = sys.stdin.readline().rstrip("\r\n")
    else:
        value = getpass.getpass("Passphrase: ")
        if confirm and getpass.getpass("Repeat passphrase: ") != value:
            raise PipelineError("Passphrases do not match.")
    check_passphrase(value)
    return value


class Proc:
    """Subprocess with stderr captured to a temp file (no pipe deadlocks)."""

    def __init__(self, cmd: List[str], *, stdin, stdout, env: Optional[dict] = None):
        self.name = Path(cmd[0]).stem
        self._err = tempfile.TemporaryFile()
        self.p = subprocess.Popen(
            cmd, stdin=stdin, stdout=stdout, stderr=self._err, env=env,
            creationflags=_NO_WINDOW,
        )

    def stderr_text(self) -> str:
        try:
            self._err.seek(0)
            return self._err.read(8192).decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            return ""

    def close(self) -> None:
        for s in (self.p.stdin, self.p.stdout):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        try:
            self._err.close()
        except OSError:
            pass


def kill_all(procs: List[Proc]) -> None:
    for pr in procs:
        if pr.p.poll() is None:
            try:
                pr.p.kill()
            except OSError:
                pass


def describe_failures(procs: List[Proc], passphrase: Optional[str]) -> str:
    parts = []
    for pr in procs:
        rc = pr.p.returncode
        if rc not in (0, None):
            msg = scrub(pr.stderr_text(), passphrase) or "(no error output)"
            parts.append(f"{pr.name} exited with code {rc}: {msg}")
    return "; ".join(parts)


def ensure_work_dir(work_dir: Optional[Path]) -> Path:
    work = Path(work_dir) if work_dir else WORK_DIR
    work.mkdir(parents=True, exist_ok=True)
    return work


# --------------------------------------------------------------------------- tree + hash
@dataclass
class Entry:
    arcname: str
    path: Path
    is_dir: bool
    size: int


def entry_header(arcname: str, is_dir: bool, size: int) -> bytes:
    nb = arcname.encode("utf-8")
    return (b"D" if is_dir else b"F") + struct.pack(">Q", len(nb)) + nb + struct.pack(">Q", size)


def _walk(path: Path, arcname: str, out: List[Entry]) -> None:
    if path.is_symlink():
        raise PackError(f"Symbolic links are not supported: {path}")
    if path.is_dir():
        out.append(Entry(arcname, path, True, 0))
        for child in sorted(os.listdir(path)):
            _walk(path / child, f"{arcname}/{child}", out)
    elif path.is_file():
        out.append(Entry(arcname, path, False, path.stat().st_size))
    else:
        raise PackError(f"Unsupported file type: {path}")


def scan_tree(root: Path) -> List[Entry]:
    """List everything under root (not root itself), sorted by archive name."""
    out: List[Entry] = []
    for child in sorted(os.listdir(root)):
        _walk(Path(root) / child, child, out)
    out.sort(key=lambda e: e.arcname)
    return out


def hash_entries(entries: List[Entry]) -> str:
    h = hashlib.sha256()
    for e in entries:
        h.update(entry_header(e.arcname, e.is_dir, e.size))
        if not e.is_dir:
            got = 0
            with open(e.path, "rb") as f:
                while True:
                    block = f.read(1 << 20)
                    if not block:
                        break
                    h.update(block)
                    got += len(block)
            if got != e.size:
                raise PipelineError(f"File changed while hashing: {e.arcname}")
    return h.hexdigest()


def _extract_zip(zpath: Path, dest: Path) -> None:
    root = dest.resolve()
    try:
        with zipfile.ZipFile(zpath) as zf:
            for info in zf.infolist():
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise PackError(f"Symbolic link inside zip is not supported: {info.filename}")
                target = (dest / info.filename).resolve()
                if target != root and root not in target.parents:
                    raise PackError(f"Unsafe path inside zip: {info.filename}")
                zf.extract(info, dest)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
        raise PackError(f"Cannot read zip {zpath.name}: {e}") from e


def collect_entries(paths, work: Path, expand_zip: bool, tmp_dirs: List[Path]) -> List[Entry]:
    entries: List[Entry] = []
    seen = set()
    if not paths:
        raise PackError("No input paths given.")
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            raise PackError(f"Input does not exist: {p}")
        name = p.name or p.resolve().name
        if not name:
            raise PackError(f"Cannot determine a name for: {p}")
        if expand_zip and p.is_file() and p.suffix.lower() == ".zip" and zipfile.is_zipfile(p):
            tmp = Path(tempfile.mkdtemp(prefix="packzip_", dir=work))
            tmp_dirs.append(tmp)
            _extract_zip(p, tmp)
            arc = p.stem
            _walk(tmp, arc, entries)  # tmp becomes a directory named after the zip
        else:
            arc = name
            _walk(p, arc, entries)
        if arc.lower() in seen:
            raise PackError(f"Two inputs share the same name: {arc}")
        seen.add(arc.lower())
    entries.sort(key=lambda e: e.arcname)
    return entries


class _HashReader:
    def __init__(self, f, h, on_bytes: Callable[[int], None]):
        self._f, self._h, self._cb = f, h, on_bytes

    def read(self, n: int = -1) -> bytes:
        data = self._f.read(n)
        if data:
            self._h.update(data)
            self._cb(len(data))
        return data


# --------------------------------------------------------------------------- pack
@dataclass
class PackResult:
    chunks: List[bytes]
    original_sha256: str
    metadata: dict


def pack(
    paths,
    passphrase: str,
    *,
    compress: bool = True,
    long_window: bool = False,
    expand_zip: bool = True,
    work_dir: Optional[Path] = None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> PackResult:
    """Pack inputs into encrypted chunks. progress(done_bytes, total_bytes) is
    called from a worker thread."""
    paths = list(paths)
    check_passphrase(passphrase)
    if long_window and not compress:
        raise PackError("long_window requires compression.")
    age = check_age_tools()
    zstd = find_tool(ZSTD_BIN) if compress else None
    work = ensure_work_dir(work_dir)
    tmp_dirs: List[Path] = []
    try:
        entries = collect_entries(paths, work, expand_zip, tmp_dirs)
        return _run_pack(entries, len(paths), passphrase, age, zstd, compress,
                         long_window, expand_zip, progress)
    finally:
        for d in tmp_dirs:  # only folders this function created
            shutil.rmtree(d, ignore_errors=True)


def _run_pack(entries, input_count, passphrase, age, zstd, compress, long_window,
              expand_zip, progress) -> PackResult:
    total_bytes = sum(e.size for e in entries)
    procs: List[Proc] = []
    box: dict = {}
    werr: list = []
    env = age_env(passphrase)
    try:
        if compress:
            zcmd = [zstd, f"-{ZSTD_LEVEL}", "-T0", "-q", "-c"]
            if long_window:
                zcmd.append(f"--long={LONG_WINDOW_LOG}")
            zcmd.append("-")
            pz = Proc(zcmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            procs.append(pz)
            pa = Proc([age, "-e", "-j", "batchpass"], stdin=pz.p.stdout,
                      stdout=subprocess.PIPE, env=env)
            procs.append(pa)
            pz.p.stdout.close()  # age owns the read end now
            sink = pz.p.stdin
        else:
            pa = Proc([age, "-e", "-j", "batchpass"], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, env=env)
            procs.append(pa)
            sink = pa.p.stdin

        def writer() -> None:
            try:
                h = hashlib.sha256()
                done = [0]

                def on_bytes(n: int) -> None:
                    done[0] += n
                    if progress:
                        progress(done[0], total_bytes)

                with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as tf:
                    for e in entries:
                        st = os.stat(e.path)
                        ti = tarfile.TarInfo(e.arcname)
                        ti.uid = ti.gid = 0
                        ti.uname = ti.gname = ""
                        ti.mtime = max(0, int(st.st_mtime))
                        if e.is_dir:
                            ti.type = tarfile.DIRTYPE
                            ti.mode = 0o755
                            ti.size = 0
                            h.update(entry_header(e.arcname, True, 0))
                            tf.addfile(ti)
                        else:
                            ti.type = tarfile.REGTYPE
                            ti.mode = (st.st_mode & 0o777) or 0o644
                            ti.size = st.st_size
                            h.update(entry_header(e.arcname, False, st.st_size))
                            with open(e.path, "rb") as f:
                                tf.addfile(ti, _HashReader(f, h, on_bytes))
                box["sha"] = h.hexdigest()
            except BaseException as exc:  # reported by the main thread
                werr.append(exc)
            finally:
                try:
                    sink.close()
                except OSError:
                    pass

        t = threading.Thread(target=writer, daemon=True)
        t.start()

        size = CHUNK_PAYLOAD_SIZE
        chunks: List[bytes] = []
        buf = bytearray()
        enc_hash = hashlib.sha256()
        enc_total = 0
        out = pa.p.stdout
        while True:
            data = out.read(1 << 20)
            if not data:
                break
            enc_hash.update(data)
            enc_total += len(data)
            buf += data
            while len(buf) >= size:
                chunks.append(bytes(buf[:size]))
                del buf[:size]
        if buf:
            chunks.append(bytes(buf))

        t.join()
        for pr in procs:
            pr.p.wait()
        failed = describe_failures(procs, passphrase)
        if failed:
            raise PackError(f"Pipeline failed: {failed}")
        if werr:
            raise PackError(f"Archiving failed: {werr[0]}") from werr[0]
        if not chunks or "sha" not in box:
            raise PackError("Pipeline produced no output.")
    except BaseException:
        kill_all(procs)
        raise
    finally:
        for pr in procs:
            pr.close()

    files = sum(1 for e in entries if not e.is_dir)
    metadata = {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hash_scheme": HASH_SCHEME,
        "original_sha256": box["sha"],
        "input_count": input_count,
        "file_count": files,
        "dir_count": len(entries) - files,
        "original_bytes": total_bytes,
        "zip_expanded": bool(expand_zip),
        "tar_format": "pax",
        "compression": {
            "enabled": bool(compress),
            "algo": "zstd" if compress else None,
            "level": ZSTD_LEVEL if compress else None,
            "long_window": LONG_WINDOW_LOG if (compress and long_window) else None,
        },
        "encryption": {"tool": "age", "mode": "passphrase"},
        "chunk_payload_size": CHUNK_PAYLOAD_SIZE,
        "chunk_count": len(chunks),
        "last_chunk_len": len(chunks[-1]),
        "encrypted_bytes": enc_total,
        "encrypted_sha256": enc_hash.hexdigest(),
    }
    log.info("packed %d files, %d bytes -> %d chunks", files, total_bytes, len(chunks))
    return PackResult(chunks=chunks, original_sha256=box["sha"], metadata=metadata)


# --------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Video Vault pack: tar -> zstd -> age -> chunks")
    ap.add_argument("paths", nargs="+", help="files, folders or .zip files")
    ap.add_argument("--no-compress", action="store_true", help="skip zstd")
    ap.add_argument("--long", action="store_true", help="zstd --long window (better for big data)")
    ap.add_argument("--no-expand-zip", action="store_true", help="store .zip files as plain files")
    ap.add_argument("--out", help="folder for chunk_*.bin + metadata.json (default: work/pack_<time>)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--passphrase-stdin", action="store_true", help="read passphrase from stdin")
    g.add_argument("--passphrase-fd", type=int, help="read passphrase from this file descriptor")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")
    try:
        pw = read_passphrase(args.passphrase_stdin, args.passphrase_fd, confirm=True)
        res = pack(args.paths, pw, compress=not args.no_compress, long_window=args.long,
                   expand_zip=not args.no_expand_zip)
    except PipelineError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    finally:
        pw = None  # drop our reference

    out = Path(args.out) if args.out else WORK_DIR / ("pack_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    if any(out.glob("chunk_*.bin")):
        print(f"ERROR: {out} already contains chunks", file=sys.stderr)
        return 1
    for i, c in enumerate(res.chunks):
        (out / f"chunk_{i:06d}.bin").write_bytes(c)
    (out / "metadata.json").write_text(json.dumps(res.metadata, indent=2), encoding="utf-8")
    print(f"chunks: {len(res.chunks)}  original sha256: {res.original_sha256}")
    print(f"written to: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
