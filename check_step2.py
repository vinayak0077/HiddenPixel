import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
SRC_INPUT = ROOT / "test_input.bin"
PACK_OUT = ROOT / "work" / "step2_pack"
UNPACK_WORK = ROOT / "work" / "step2_unpack"
PASS = "correct horse battery staple test"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def run(args, passphrase):
    return subprocess.run(
        [sys.executable, *args],
        input=(passphrase + "\n").encode(),
        capture_output=True,
        cwd=ROOT,
    )


def main() -> int:
    if not SRC_INPUT.exists():
        print("Missing test_input.bin. Create it first.")
        return 1

    import shutil
    for p in (PACK_OUT, UNPACK_WORK, ROOT / "work" / "step2_wrong"):
        shutil.rmtree(p, ignore_errors=True)

    original_hash = sha256(SRC_INPUT)
    print(f"Original SHA-256: {original_hash}")

    # 1. Pack
    for p in (PACK_OUT, UNPACK_WORK):
        p.mkdir(parents=True, exist_ok=True)
    r = run([str(SRC / "pack.py"), str(SRC_INPUT), "--out", str(PACK_OUT),
             "--passphrase-stdin"], PASS)
    if r.returncode != 0:
        print("PACK FAILED:\n", r.stderr.decode(errors="replace"))
        return 1
    print("Pack: OK")

    chunks = sorted(PACK_OUT.glob("chunk_*.bin"))
    print(f"  chunks written: {len(chunks)}")
    if not (PACK_OUT / "metadata.json").exists():
        print("FAIL: metadata.json missing")
        return 1

    # 2. Unpack with correct passphrase
    r = run([str(SRC / "unpack.py"), str(PACK_OUT), "--work-dir", str(UNPACK_WORK),
             "--passphrase-stdin"], PASS)
    if r.returncode != 0:
        print("UNPACK FAILED:\n", r.stderr.decode(errors="replace"))
        return 1

    # Find the restored file anywhere under the work folder and compare hashes.
    restored = [p for p in UNPACK_WORK.rglob("*") if p.is_file()
                and p.name == SRC_INPUT.name]
    if not restored:
        print("FAIL: restored file not found. Files present:")
        for p in UNPACK_WORK.rglob("*"):
            print("  ", p)
        return 1
    match = sha256(restored[0]) == original_hash
    print(f"Unpack restored: {restored[0]}")
    print("Hash match:", "YES" if match else "NO")
    if not match:
        return 1

    # 3. Wrong passphrase must fail
    r = run([str(SRC / "unpack.py"), str(PACK_OUT), "--work-dir",
             str(ROOT / "work" / "step2_wrong"), "--passphrase-stdin"], "wrong pass")
    if r.returncode == 0:
        print("FAIL: wrong passphrase was accepted")
        return 1
    print("Wrong passphrase rejected: OK")

    print("\nSTEP 2 PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())