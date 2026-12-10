"""Step 4 end-to-end check: encode a small file, decode it, compare SHA-256.

Run from the project root:   python check_step4.py
Uses a random passphrase generated at run time (never printed, never saved).
Only touches work\\step4_check, which this script creates and clears.

Note: pipeline.encode() raises on failure; pipeline.decode() REPORTS failure by
returning DecodeOutput(ok=False, message=...), so decode results are checked via .ok.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from video_vault import pipeline  # noqa: E402

WORK = ROOT / "work" / "step4_check"
results = []


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return ok


def files_under(d: Path):
    return [p for p in d.rglob("*") if p.is_file()] if d.exists() else []


def main() -> int:
    if WORK.exists():
        shutil.rmtree(WORK)
    (WORK / "in").mkdir(parents=True)

    # test data: 2 MB random + 1 MB compressible text
    src = WORK / "in" / "test.bin"
    src.write_bytes(os.urandom(2 * 1024 * 1024) + (b"video vault test line\n" * 50000))
    original_hash = sha(src)
    passphrase = secrets.token_urlsafe(24)

    stages = []

    def progress(stage, done, total):
        if not stages or stages[-1] != stage:
            stages.append(stage)

    # 1. encode (raises on failure)
    t0 = time.time()
    enc_dir = WORK / "enc"
    try:
        pipeline.encode([src], enc_dir, passphrase, progress=progress)
    except Exception as e:
        check("encode runs", False, f"{type(e).__name__}: {e}")
        return 1
    check("encode runs", True, f"{time.time() - t0:.1f}s, stages: {' > '.join(stages)}")

    masters = list(enc_dir.glob("*.master.mkv"))
    uploads = list(enc_dir.glob("*.upload.mp4"))
    manifests = list(enc_dir.glob("*.manifest.json"))
    check("master, upload copy and manifest exist",
          len(masters) == 1 and len(uploads) == 1 and len(manifests) == 1,
          f"{len(masters)} master, {len(uploads)} upload, {len(manifests)} manifest")
    if not (masters and manifests):
        return 1
    master, manifest = masters[0], manifests[0]

    # 2. manifest cleanliness (raw text, since json.load hides duplicate keys)
    raw = manifest.read_text(encoding="utf-8")
    n_settings = raw.count('"video_settings"')
    check("manifest has exactly one video_settings", n_settings == 1, f"found {n_settings}")
    abs_paths = re.findall(r'[A-Za-z]:\\\\[^"]*|[A-Za-z]:/[^"]*', raw)
    check("manifest has no absolute paths", not abs_paths, ", ".join(abs_paths[:3]))
    for secret_word in ("passphrase", "password"):
        check(f"manifest does not mention '{secret_word}'", secret_word not in raw.lower())

    # 3. decode with the right passphrase
    stages.clear()
    ok_dir = WORK / "out_ok"
    t0 = time.time()
    try:
        res = pipeline.decode(master, ok_dir, passphrase, manifest, progress=progress)
    except Exception as e:
        check("decode runs", False, f"{type(e).__name__}: {e}")
        res = None
    if res is not None:
        check("decode reports ok", res.ok, f"{time.time() - t0:.1f}s - {res.message}")
        print(f"       stages: {' > '.join(stages)}")
        got = [p for p in files_under(ok_dir) if p.name == "test.bin"]
        check("recovered file exists", len(got) == 1, f"{len(files_under(ok_dir))} file(s) in output")
        if got:
            check("SHA-256 matches original", sha(got[0]) == original_hash)

    # 4. wrong passphrase: must report failure and write nothing
    bad_dir = WORK / "out_bad"
    try:
        bad = pipeline.decode(master, bad_dir, passphrase + "x", manifest)
        check("wrong passphrase is rejected", not bad.ok, bad.message)
        check("failure message does not contain the passphrase",
              passphrase not in bad.message and (passphrase + "x") not in bad.message)
    except Exception as e:
        # raising is also a rejection, but decode is meant to report, so flag it
        check("wrong passphrase is rejected", False, f"raised {type(e).__name__} instead of reporting")
    check("wrong passphrase writes no output", not files_under(bad_dir))

    # 5. manifest with a bogus tool path must not be used
    evil = "C:\\\\evil\\\\evil.exe"
    data = json.loads(raw)
    data["ffmpeg_path"] = evil
    if isinstance(data.get("video_settings"), dict):
        data["video_settings"]["ffmpeg_path"] = evil
    tampered = WORK / "tampered.manifest.json"
    tampered.write_text(json.dumps(data), encoding="utf-8")
    evil_dir = WORK / "out_evil"
    try:
        ev = pipeline.decode(master, evil_dir, passphrase, tampered)
        got = [p for p in files_under(evil_dir) if p.name == "test.bin"]
        check("bogus manifest ffmpeg_path is ignored",
              ev.ok and len(got) == 1 and sha(got[0]) == original_hash,
              "" if ev.ok else ev.message)
    except Exception as e:
        check("bogus manifest ffmpeg_path is ignored", False, f"{type(e).__name__}: {e}")

    print()
    print("STEP 4 PASSED" if all(results) else f"STEP 4 FAILED ({results.count(False)} check(s))")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
