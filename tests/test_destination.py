"""Run from the src folder:
    python test_destination.py ok   ACCOUNT_LABEL    (really uploads one private video)
    python test_destination.py fail                  (unknown account, uploads nothing)
"""
import os
import sys
import tempfile
import time
from pathlib import Path

import app
import uploads_log

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("ok", "fail") or (mode == "ok" and len(sys.argv) < 3):
        sys.exit(__doc__)
    account = sys.argv[2] if mode == "ok" else "no-such-account"
    passphrase = "test-passphrase-123"

    src = Path(tempfile.mkdtemp()) / "one_mb.bin"
    src.write_bytes(os.urandom(1024 * 1024))
    work = Path(app._work_dir())
    before = set(work.glob("vv_up_*"))

    api = app.Api()
    started = api.start_encode([str(src)], passphrase, destination="upload",
                               privacy="private", account_label=account)
    print("start:", started)
    if not started["ok"]:
        sys.exit(1)
    while api.get_state()["busy"]:
        time.sleep(2)

    up = api.get_upload_status()
    job = api.get_state()["snapshot"]
    print("encode:", job.get("result"))
    print("upload:", up)
    left = set(work.glob("vv_up_*")) - before
    print("work folder:", work)
    print("new folders left:", [str(p) for p in left])
    print("input still there:", src.exists())
    print("passphrase leaked:", passphrase in str(up) + str(job))

    if mode == "ok":
        passed = up["state"] == "done" and not up["warning"] and not left
    else:
        listed = api.list_uploadable().get("entries", [])
        ids = {(p / ".vv_entry").read_text() for p in left if (p / ".vv_entry").is_file()}
        entries = [uploads_log.get_entry(i, path=app._log_path()) for i in ids]
        passed = (up["state"] == "failed" and len(left) == 1 and len(entries) == 1
                  and not entries[0].get("video_id")
                  and entries[0].get("local_policy") == "delete_after_upload"
                  and any(e["entry_id"] in ids for e in listed))
    print("PASS" if passed else "FAIL")


if __name__ == "__main__":          # required on Windows with multiprocessing
    main()
