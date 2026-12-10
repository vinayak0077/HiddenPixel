# Video Vault (HiddenPixel) - Progress

Status key: Not started, In progress, Tested, Passed, Reported done (needs test), Failed, Deferred

Last updated: 2026-12-10

| Step | Files | Status | Notes |
|---|---|---|---|
| 1. Core format and FEC | config.py, frame_format.py, fec.py, tests/test_fec.py | Passed | 17 tests |
| 2. Pack and unpack | pack.py, unpack.py, check_step2.py | Passed | 65 chunks, SHA-256 match, wrong passphrase rejected |
| 3. Rendering and encoding | render.py, encode_video.py | Passed | Self-tests pass. Post-fix manifest checked: x264_crf 0, no absolute paths. |
| 4. Decoding and parallel | decode_video.py, parallel.py | Passed | check_step4 13/13. test_roundtrip 13/13. Damage, dropped-frame and heavy-damage cases pass. |
| 5. Status and dashboard | status.py, dashboard.html | Passed | Live job state, stall warning, per-task progress. |
| 6. YouTube upload (Option B) | youtube_auth.py, youtube_upload.py, app.py (start_youtube_upload) | Passed | Real round trip: 4,376,746-byte upload (ID kR3VCzDhAWQ), unlisted, downloaded with yt-dlp without cookies, decoded in app, "SHA-256 verified". |
| 7. App shell | app.py, main.py, video_vault/pipeline.py | Passed | Encode, decode, wrong passphrase rejected, passphrase kept out of messages and status.json. |
| 8. Packaging and tests | build/, tests/test_roundtrip.py, tests/test_hardening.py | Deferred | Draft build files exist. Not yet run. Deferred until features are stable. |
| Update 1 (B1 upload log, B5 manifest copies) | uploads_log.py, app.py log hook, dashboard Upload log tab | Passed | 21 unit tests. Entries record on encode. Save link and rename work. Row builder bug (e.id vs entry_id) fixed. |
| Upload system (B3) | app.py (list_uploadable, start_upload, get_upload_status), dashboard Upload tab | Passed | Upload with unlisted/private/public choice, generated title (log title · ID prefix), double-upload refused. Confirmed working. |
| Decode from log (B3 extra) | dashboard decode log picker | Passed | Picking an uploaded vault fills the link; decode verified. |
| Destination options | app.py encode destination, dashboard destination choice | Reported done (needs test) | Save only, Upload only, Save and upload. Upload-only and failed-upload paths still need the manual tests. |
| Decode viewer (B12) | app.py viewer_* methods, config.py, dashboard Viewer tab | Reported done (needs test) | Under 400 MB stays in work/viewer/, 60-minute expiry, Save copy, Close viewer. 400 MB+ save-folder rule not yet tested with a large file. |

## Design notes

- `pipeline.encode()` raises on failure. `pipeline.decode()` returns `DecodeOutput(ok=False, ...)`. Callers must check `.ok`.
- Stage names: encode packing > encoding > finalizing > done. Decode reading video > sampling cells > rebuild > parity recovery > unpacking > done.
- Tool lookup: `pipeline._resolve_ffmpeg()` uses `pack.find_tool`. The decoder never uses a tool path from the manifest.
- YouTube downloads for decode: yt-dlp downloads unlisted videos without cookies. Private and public-with-restrictions need a browser sign-in, which currently fails with Chrome on this PC.
- Upload titles: `<log title> · <first 8 chars of file_id>`, capped at 100 characters.
- Viewer files live in `work\viewer\`, expire 60 minutes after last access, and are removed on startup, viewer close, exit and by a sweep every minute.

## Open items

1. **Manual tests pending** for destination options (upload only, failed upload keeps files) and the viewer (expiry at 5 seconds, Save copy, the 400 MB save-folder rule).
2. **Test entries in `uploads_log.json`.** Remove the `vv3mb.bin` entries that were never uploaded. Close the app first.
3. **Earlier manifests** still contain an absolute `ffmpeg_path`. The decoder ignores it. Re-encode if you want clean files.
4. **Packaging (Step 8).** Run `build\build.bat`, record the size of `dist\HiddenPixel`, and test the built `.exe` once. This also verifies the `sys._MEIPASS\bin` tool lookup (A1). Do this once features settle.
5. **Review pending:** `parallel.py` (FrameSpec, build_layout) and `unpack.py` against the new envelope limits.
6. **Free-disk-space check** before extraction (backlog).
7. **Cosmetic:** the comment on line 50 of `encode_video.py` still says "not lossless". No effect on output.
8. **Quota:** each upload uses about 1,600 of the daily 10,000 units. Quota errors are reported, not retried.
9. **Upload privacy in the plan:** updated to unlisted (see PLAN.md changes). Public uploads still need the confirmation checkbox.

## Next actions

1. Run the destination tests (upload only with a 1 MB file, then the failed-upload test with the account disconnected).
2. Run the viewer tests: viewer_preview on a `.md` file, Save copy, Close viewer, and the 5-second expiry check.
3. Clear the test entries in `uploads_log.json`.
4. Test the 400 MB save-folder rule once.
5. Package the app once features are confirmed (Step 8).