# Video Vault (HiddenPixel): Project Plan

## 1. Project context

Video Vault is a Windows Python desktop app that stores files as lossless, decodable black-and-white video. It is not supported on macOS for now.

**Encode pipeline:**
input (single file, multiple files, folder, or zip) → tar → zstd -3 (lossless) → age passphrase encryption (subprocess) → fixed-size chunks → per-frame Reed-Solomon (reedsolo, ~20% redundancy) → cross-frame XOR parity (group N=20) → 1920×1080 frames of 8×8-pixel cells (black=1, white=0), with a sync pattern and 1-cell margin → ffmpeg: FFV1/MKV lossless master + H.264 4:4:4 upload copy → `manifest.json` (settings, file ID, SHA-256 of the original input, video ID if uploaded).

**Decode pipeline:**
video (local file, or downloaded with yt-dlp) → ffmpeg frame stream → sample cells → Reed-Solomon → CRC checks → collect chunks → parity rebuild → reassemble → age decrypt → zstd decompress into staging → SHA-256 check → save or viewer.

**Hard rules:**
- Lossless only. No lossy step anywhere.
- Never write an output file unless the SHA-256 matches the original.
- The passphrase lives only in memory for the current job. It is never written to disk, logs, or `status.json`.
- No custom cryptography.
- Python with NumPy, multiprocessing, and reedsolo. ffmpeg, age, and zstd run as subprocesses.
- Decoding reports missing chunks rather than producing a partial file.
- Secrets (passphrases, OAuth keys, tokens) never go in the project folder, logs, status files, or chats.

**Status:** `status.json` is written atomically (temp file, then rename), with per-task state (pending, running, done, failed), percentage, counters, and result. It contains no secrets.

**App:** A pywebview window with a tabbed dashboard: Encode / Decode, Upload log, Upload, and Viewer. The passphrase is entered in a password field in the window. Buttons: Save, Save and exit, Delete and exit (typed "DELETE" confirmation, per-item report). The retrieval location is chosen with a native folder picker. Only paths the program created can be deleted. Packaged with PyInstaller for Windows (packaging deferred).

**Upload modes:**
- **(A) Save for manual upload:** the app writes the FFV1 master, the H.264 copy and the manifest to a folder you choose. You upload the copy yourself, then paste the link into the upload log.
- **(B) YouTube upload from the app:** privacy is chosen per upload (unlisted by default, or private or public with a confirmation checkbox). The title is generated from the log title and the file ID. The video ID and URL go into the upload log automatically.
- **Destination:** each encode can save only, upload only (local copy removed after YouTube confirms), or save and upload.
- **Decoding:** paste a YouTube link, pick an uploaded vault from the log, or browse for a local file. Unlisted videos download without cookies.

## 2. Status

Per-step status lives in `progress.md`, which is the source of truth. Steps 1 to 7 and the Update 1 and upload features are passed. Step 8 (packaging) is deferred until features are stable.

## 3. Project layout

```
HiddenPixel/
├── .venv/              local Python environment (not packaged)
├── bin/                tools bundled with the app
│   ├── ffmpeg.exe      essentials build
│   ├── age.exe
│   ├── age-plugin-batchpass.exe
│   └── zstd.exe
├── build/              build.bat, video_vault.spec (drafts, assumptions in A3)
├── src/                application code
├── tests/              test_fec.py, test_roundtrip.py, test_hardening.py,
│                       test_uploads_log.py, test_youtube_mock.py
├── output/             recovered files (outside the status folder)
├── work/               temporary staging; work/viewer/ holds in-app decoded files
├── pytest.ini          sets pythonpath = src
├── uploads_log.json    upload log (data file, project root)
├── PLAN.md
└── progress.md
```

## 4. Amendments

### A1: Bundled tools and lookup order
- `ffmpeg`, `age`, `age-plugin-batchpass`, and `zstd` live in `bin\` and are bundled into the app. Nothing depends on what's installed on the PC.
- `find_tool` searches, in order:
  1. `bin\` next to the project root, or next to the executable when frozen
  2. `sys._MEIPASS\bin` when running under PyInstaller
  3. System PATH (fallback only)
- Affects: `pack.py`, `unpack.py`, `encode_video.py`, `decode_video.py`.
- `encode_video.py` does not call `find_tool` itself: `video_vault/pipeline.py` passes the path in as `ffmpeg_path`. Run directly, it uses PATH.
- Status: implemented for the project folder (works without PATH). The `sys._MEIPASS\bin` branch is unverified until packaging (Step 8).
- The decoder never takes a tool path from the manifest. It uses `VIDEO_VAULT_FFMPEG`, set by `pipeline._resolve_ffmpeg()`.

### A2: ffmpeg replaced with the essentials build
- The 220 MB full build is replaced with the Gyan.dev essentials build. The app needs FFV1, libx264, rawvideo, and the matroska and mp4 muxers.
- Verify before relying on it:
  ```powershell
  .\bin\ffmpeg.exe -hide_banner -encoders | Select-String "ffv1|libx264|rawvideo"
  .\bin\ffmpeg.exe -hide_banner -muxers | Select-String "matroska|mp4"
  ```
- Fallback: if a required encoder or muxer is missing, find a build that has it. Don't delete the current one until the replacement is confirmed.
- Status: verified (encoders and muxers present).

### A3: App size target
- Baseline: `bin\` was 233 MB, almost all from the full ffmpeg build. The `.venv` (105 MB) and tests are not part of the app.
- Current: `bin\` is about 118 MB (ffmpeg about 105 MB, the other tools about 13 MB), before the app code.
- Target: roughly 120 to 180 MB for the packaged app. Prefer `--onedir` over `--onefile`.
- Add unused modules to `excludes` in `video_vault.spec`: tkinter, unittest, pydoc, test, matplotlib, pandas, scipy, PIL. Check for import errors after each change.
- Skip UPX, since Windows Defender often flags UPX-packed executables.
- After `build\build.bat`, record the 15 largest files and the total size of `dist\HiddenPixel`.
- Draft `video_vault.spec` assumes: entry point `src\main.py`; `dashboard.html` in `src\`; `bin\` bundled as `bin`; `console=False` (switch to `True` to debug a silent start). Confirm each on the first build.
- Status: drafts written, not yet run.

### A4: Packaging is Windows-only for now
- macOS builds are out of scope until there's a need.
- PyInstaller builds must run on the OS they're built on.

### A5: Step 2 status
- Done. `pack.py` and `unpack.py` passed `check_step2.py` and the later round-trip tests.

### A6: Verification order
1. Tool check: ffmpeg encoders and muxers, age, zstd.
2. Step 2 round trip (`check_step2.py`).
3. Step 3 and Step 4: encode and decode a few MB, full SHA-256 match.
4. `pytest tests\test_roundtrip.py -v`: single file, multiple files, folder, zip, `--no-compress`, one corrupted frame, a dropped frame, and heavy damage.
5. App end-to-end through the window: encode, decode, save, compare hashes.
6. Wrong passphrase is rejected.
7. Packaging, then run the built app on this machine.
8. YouTube round trip (Step 6): upload, download without cookies, decode, SHA-256 verified.

### A7: Prompt rules for build chats
- Each step's chat gets the shared project context from section 1, followed by that step's prompt.
- Each chat creates only the files listed for its step, complete and runnable, and ends by listing those files and the test command.
- Fix errors in the chat that wrote the file, pasting the full error and any related files.
- When a dashboard fix is needed, paste the full current `dashboard.html`, not a fragment.

### A8: Manifest trust audit
- The decoder once read an absolute `ffmpeg_path` from the manifest. It is now ignored.
- Treat all manifest fields as untrusted input.
- Audit done (read-only): no manifest field controls a program, path or output location. Tools come from `find_tool`; the SHA-256 comes from the encrypted envelope, not the manifest.
- The manifest is optional for decoding with default settings; the video carries its own envelope.
- Old manifests still contain the absolute `ffmpeg.exe` path. Re-encode to get clean ones.
- Hardening status: patches applied to `decode_video.py` and `video_vault/pipeline.py`; test_hardening (8) and test_roundtrip (13) pass; check_step4.py passed 13 of 13.
- Lesson: `chunk_payload_size` may exceed `encrypted_bytes` (one short chunk), so it is bounded 1 to 2**31, not by the payload size.
- Applied limits:
  - Cap `total_chunks` to `0 < total <= total_frames`.
  - Range-checked `_num()` helper for every numeric manifest field. Limits: rs_block 2-255, rs_nsym 0 to rs_block-1, parity_group 1-1000, cell 1-64, margin 0-16, threshold 1-255, sync_tolerance 0-0.5, width/height 16-8192.
  - Catch-all `except` in `pipeline.decode()` so failures return `ok=False` instead of killing the worker thread.
  - `_parse_rate` validated (regex, 0 < fps <= 240); probed frame count preferred; `probe_video` parsing wrapped in `DecodeError`.
  - `black_is_one` must be a real boolean; `_find` limited to top level, `video_settings`, `pipeline_settings`.
  - Envelope numbers validated (`chunk_payload_size`, `encrypted_bytes` positive; `long_window` 10-31 or a plain boolean).
  - Packed-chunk count capped at 1,000,000 (adjustable); envelope must be a JSON object.
  - Decision: with no manifest, a real video decodes with defaults (ok=True); only non-videos fail with ok=False.
- Still open: check limits against `parallel.py` (FrameSpec, build_layout) and `unpack.py`; confirm how `pack.py` stores `long_window` (it stores 27 or None, which passes).
- Backlog: free-disk-space check before extraction.

### A9: Upload privacy default
- Default is unlisted, not private. Unlisted videos can be downloaded by yt-dlp without cookies, which decoding from YouTube depends on.
- Public uploads require a confirmation checkbox in the app.
- Private uploads cannot be downloaded without a browser sign-in, which currently fails with Chrome on this PC.

### A10: Upload logging
- Uploads made through the app's upload path write the video ID and URL to `uploads_log.json`.
- Uploads made by command line do not. Use the Save link box for those.
- Decoding does not write to the log. The log records vaults, not decodes.

### A11: Destination and local deletion
- "Upload only" deletes the local copy only after YouTube confirms the upload, and only files the app created under `work\`.
- A failed upload keeps the local files and leaves the entry listed as uploadable.
- Each log entry records `local_policy` ("keep" or "delete_after_upload") so the choice survives a restart.

### A12: Decode viewer storage
- Under 400 MB (total restored size): files stay in `work\viewer\` and expire 60 minutes after last access. Expiry is checked every minute while the app runs, at startup, when the viewer closes, and on exit.
- 400 MB or more: a save folder is required before decoding. Saved files are never deleted automatically.
- "Save copy" copies an in-app file to a folder the user picks. The copy is never automatic.
- Viewer previews text (1 MB limit) and images (20 MB limit). Video, audio and other files open in the default system application. No local server is used.
- Item IDs are opaque hashes. Files are never executed.

## 5. Build steps

1. **Core format and FEC:** `config.py`, `frame_format.py`, `fec.py`, `tests/test_fec.py`. Done.
2. **Pack and unpack:** `pack.py`, `unpack.py`. Chunks, age, zstd, SHA-256, staging. Done.
3. **Rendering and video encoding:** `render.py`, `encode_video.py`. Done.
4. **Decoding and parallel processing:** `decode_video.py`, `parallel.py`. Done.
5. **Status and dashboard:** `status.py`, `dashboard.html`. Done.
6. **YouTube upload (Option B):** `youtube_auth.py`, `youtube_upload.py`, app upload methods. Done: real round trip confirmed (unlisted upload, yt-dlp download without cookies, decode, SHA-256 verified).
7. **App shell:** `app.py`, `main.py`. Done.
8. **Packaging and final tests:** `build/video_vault.spec`, `build/build.bat`, `tests/test_roundtrip.py`. Deferred until features are stable.

**Stage acceptance (whole project):**
- The local lossless round trip returns a byte-identical file, verified by SHA-256.
- Encrypted data is unreadable without the passphrase.
- The decoder reports missing chunks clearly and writes no partial output.
- A 1-hour video at the chosen settings decodes on the i5 laptop in under 60 minutes.
- The dashboard reflects the real job state and exposes no secrets.

**Out of scope for now:** a GUI with controls beyond the features listed in section 1, multiple files per video beyond what pack already handles, hosting on Netlify or any remote server, audio storage, macOS support, a local media server.

## 6. Backlog (next update)

### B1: Internal upload log
- Built: `uploads_log.json` records each encoded vault (title, file name, file ID, size, date, manifest and metadata copies, video ID, URL, local policy).
- Titles are editable in the app. Editing a title does not yet update YouTube (open).
- Writes are atomic. The log never contains the passphrase, keys, or tokens.

### B2: Connection panel (for sharing the app)
- Not built. Connecting an account is still done from the terminal.
- Planned: a panel where a user enters their Google OAuth client ID and secret, then clicks Connect.
- Keys would be saved in the OS credential store (`keyring`), not in project files.
- Shows connection status per account label, with a Disconnect button.
- Each person creates their own Google Cloud project and keys.
- Warns that OAuth apps in "Testing" status need re-authorization about every 7 days.

### B3: Upload panel
- Built: Upload tab lists uploadable vaults, takes a log title, generates the YouTube title (log title · first 8 characters of the file ID, capped at 100 characters), and offers Unlisted (default), Private, or Public (with a confirmation checkbox).
- Double uploads are refused. Uploads run in a background thread with a status poll.
- Open: quota usage display, and suggested titles with an auto-incrementing "part 01 of 03" index.

### B4: Verify-before-save for uploads
- Not built. The download-and-decode check is done by hand after each upload.
- Planned: after an upload, download the video back and run a full decode before marking it done.

### B5: Manifest backup
- Built for encode entries: the manifest and metadata are copied into the log entry.
- Used as a safety net for non-default settings. Decoding works without it for default settings.

### B6: Resume interrupted jobs
- Not built.
- If an encode or decode stops partway, resume from the last completed chunk or frame range instead of starting over.
- Uses `status.json` and the staging files in `work/`.
- Resumes only if the input and settings still match the manifest. Otherwise starts fresh and says so.

### B7: Dry run (optional, low priority)
- Not built. Shows the expected frame count, video length, upload size, and estimated time before starting. Built last.

### B8: Local profiles
- Not built.
- Profiles, each with a username and password, so several people (or several vaults) can share one install.
- Store only a salted, slow password hash (`argon2` or `scrypt`), never the plain password.
- Each profile has its own upload log and its own keys in the OS credential store.
- Profiles separate users on this machine. They do not replace the encryption passphrase.
- Anyone with access to the project files can read the profile list, so this is organization, not strong security.

### B9: Export and import of the log
- Not built.
- Export `uploads_log.json` (optionally with the B5 manifests) to a chosen file.
- Import validates the format and merges records without duplicating video IDs.
- Exports never include keys, tokens, or passphrases.

### B10: Thumbnail generation (undecided)
- Not built. Render a small image with vault name, file name, size, and date, and use it as the YouTube thumbnail.
- Cosmetic, and adds an image step. Revisit after B3 is complete.

### B11: Upload progress indicator
- Partly built: the Upload tab shows a progress bar with bytes sent and total bytes, and the status line shows the result.
- Still open: a clear Waiting / Uploading / Uploaded / Failed label on each log entry, and a moving "waiting" signal when no percentage is available.
- "Uploaded" means the API returned a video ID. It does not mean YouTube has finished processing, or that the download decodes (that is B4).
- Progress moves once per 8 MB chunk, so a small file jumps straight to done.
- No tokens or passphrases in the progress data.

### B12: Decode viewer and size-based storage
- Built, pending manual tests: decoded totals under 400 MB stay in `work\viewer\`; totals of 400 MB or more require a save folder.
- Viewer tab: list, text and image preview (1 MB and 20 MB limits), open in default player, Save copy, Close viewer, 60-minute expiry with a 60-second sweep.
- Open: the 400 MB save-folder rule has not been tested with a file of that size.

**Built, pending tests:** destination options (upload only, save and upload, failed-upload keeps files).

**Built:** decode from upload log (log picker fills the link box).

**Dependencies:**
- B1 first, since B3, B5, and B9 use the log.
- B8 before B2 if profiles own the keys.
- B2 depends on Step 6 (done).
- B3 depends on B1 and B2 for multi-account use; single-account upload works without B2.
- B4 depends on B3.
- B11 extends the B3 upload button.
- B6 is best done after Steps 2 and 4 are stable (done).

**Notes:**
- Automating titles and uploads for your own videos within quota is fine. Bulk-uploading many videos, or using accounts you don't own, is not, and can get projects suspended.
- Each upload uses about 1,600 of the daily 10,000 quota units. Quota errors are reported and not retried.
- Keep these features behind the Option A / Option B split, so the app works without any YouTube keys.

## 7. Next actions

1. Finish the manual tests for destination options: upload only with a 1 MB file, and the failed-upload test with the account disconnected.
2. Finish the viewer tests: text preview of a `.md` file, Save copy, Close viewer, and the 5-second expiry check. Then test the 400 MB save-folder rule once.
3. Clear the test entries (`vv3mb.bin`, never uploaded) from `uploads_log.json`. Close the app first.
4. Decide on B2 (connection panel) only if you plan to share the app. Otherwise skip it.
5. Package the app (Step 8) once features are stable: run `build\build.bat`, record the size, test the built `.exe` once (encode, decode, wrong passphrase), and verify the `sys._MEIPASS\bin` lookup.