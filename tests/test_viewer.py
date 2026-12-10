"""Run from the src folder:  python test_viewer.py
Encodes a small .md file, decodes it, then checks the viewer. Takes a few minutes at most.
Note: it empties the in-app viewer and adds one test entry to the upload log."""
import os
import shutil
import tempfile
import time
from pathlib import Path

import app
import config

PASSPHRASE = "test-passphrase-123"


def wait(api):
    while api.get_state()["busy"]:
        time.sleep(1)
    return api.get_state()["snapshot"].get("result") or {}


def listing(folder):
    return set(os.listdir(folder)) if folder.is_dir() else set()


def check(name, ok):
    print("PASS" if ok else "FAIL", "-", name)
    return ok


def main():
    tmp = Path(tempfile.mkdtemp(prefix="vv_test_"))
    note = tmp / "note.md"
    note.write_text("# Viewer test\nhello\n", encoding="utf-8")
    downloads = Path.home() / "Downloads"
    viewer = Path(config.VIEWER_DIR)

    api = app.Api()
    api.viewer_close()
    api._location = str(tmp)
    started = api.start_encode([str(note)], PASSPHRASE)
    assert started["ok"], started
    result = wait(api)
    assert result.get("ok"), result
    video = next(tmp.glob("VideoVault_*/*.upload.mp4"))

    def decode():
        started = api.start_decode(str(video), PASSPHRASE)
        assert started["ok"], started
        result = wait(api)
        assert result.get("ok"), result

    before = listing(downloads)
    decode()
    files = [p for p in viewer.rglob("*") if p.is_file()]
    results = [check("restored file is in work/viewer", [p.name for p in files] == ["note.md"]),
               check("nothing new in Downloads", listing(downloads) == before),
               check("no Restored_ folder", not list(tmp.glob("Restored_*")))]

    item = api.viewer_list()["items"][0]
    preview = api.viewer_preview(item["id"])
    results.append(check("preview returns the text", preview.get("kind") == "text"
                         and "hello" in preview.get("text", "")))

    closed = api.viewer_close()
    results.append(check("viewer_close empties work/viewer",
                         closed["ok"] and closed["deleted"] == 1 and not listing(viewer)))

    old_ttl = config.VIEWER_TTL_SECONDS
    config.VIEWER_TTL_SECONDS = 5          # in memory only; config.py is not edited
    try:
        decode()
        early = api.viewer_sweep()
        time.sleep(6)
        late = api.viewer_sweep()
    finally:
        config.VIEWER_TTL_SECONDS = old_ttl
    results.append(check("sweep keeps a fresh item", early["deleted"] == 0))
    results.append(check("sweep removes it after 5 seconds",
                         late["deleted"] == 1 and not listing(viewer)))

    shutil.rmtree(tmp, ignore_errors=True)   # the folder this test made
    print("ALL PASSED" if all(results) else "SOMETHING FAILED")


if __name__ == "__main__":                   # required on Windows with multiprocessing
    main()
