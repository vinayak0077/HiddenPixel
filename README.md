# HiddenPixel

HiddenPixel stores your files as black-and-white video. Files are compressed, encrypted with a passphrase, split into error-corrected frames, and rendered as a lossless video. The video can be kept locally or uploaded to YouTube, and decoded back to the original files with the same passphrase.

It runs as a Windows desktop app built with Python and pywebview.

> **Important:** YouTube's terms don't allow using it as file storage, and videos can be removed without warning. Keep a copy of your original files. HiddenPixel is an experiment, not a backup service.

## Features

- **Encode** a file, several files, a folder, or a zip into a video.
- **Save, upload, or both.** Save to a folder you choose, upload to YouTube only (the local copy is deleted after YouTube confirms), or do both.
- **Decode** from a local video or a YouTube link, or pick an uploaded vault from the log.
- **SHA-256 verification.** Nothing is saved unless the restored data matches the original.
- **Upload log** with rename, manual link entry, search, and filters.
- **Upload tab** with Unlisted (default), Private, or Public privacy, and a generated YouTube title.
- **Viewer.** Small decoded results stay in the app for 60 minutes. Large ones are saved to a folder you choose.
- **Task window** that tracks each job's steps and progress.

## How it works

Input → tar → zstd compression → age encryption → fixed-size chunks → Reed-Solomon error correction and cross-frame parity → 1920×1080 frames of 8×8-pixel cells → FFV1 lossless master and H.264 upload copy.

Decoding reverses each step, and the output is written only after the SHA-256 check passes.

## Screenshots

<!-- Add the images below. Save them in a docs/ folder and update the paths. -->

### 1. Encode / Decode page
![Encode and decode page](docs/encode-decode.png)

Take this screenshot while the app is idle, with a folder chosen and one input added. It shows the layout and the three cards (Source, Output, Run).

### 2. Task window during an encode
![Task window](docs/task-window.png)

Take this while an encode is running, with the task panel open. It shows the top progress bar and the per-task status chips.

### 3. Upload log
![Upload log](docs/upload-log.png)

Take this with at least two entries, one with a YouTube link and one without. It shows the card layout and the search and filter bar.

### 4. Upload tab
![Upload tab](docs/upload-tab.png)

Take this with a vault selected, so the title, privacy choice and account fields are filled in. Don't include a real account name if you'd rather keep it private.

### 5. Viewer
![Viewer](docs/viewer.png)

Take this after a small decode, with a text file open in the preview.

## Screenshot guidance

- **Hide personal data.** Blur or crop your YouTube URLs, Downloads paths, Windows username, and any email address. Titles are fine.
- **Don't show the passphrase field with text in it,** or any client secret.
- **Use the dark theme** that the app shows by default, so the screenshots match.
- **Keep each image under 1 MB** if possible, as PNG or JPG.

## Setup (from source)

1. Install Python 3.11 or later.
2. Create a virtual environment and install the dependencies:
   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   pip install numpy reedsolo pywebview keyring pytest google-api-python-client google-auth-oauthlib google-auth-httplib2 yt-dlp
   ```
3. Put `ffmpeg.exe`, `age.exe`, `age-plugin-batchpass.exe` and `zstd.exe` in the `bin\` folder. These are not included in the repository, so download them from their official sources.
4. Run the app:
   ```powershell
   python src\main.py
   ```

## YouTube setup (optional)

Uploading needs your own Google Cloud project with the YouTube Data API v3 enabled and a Desktop OAuth client. Store the downloaded client JSON outside the project folder, and point the app to it with the `VV_CLIENT_SECRET` environment variable. Never commit it.

Connect an account from the terminal:

```powershell
python -c "import sys; sys.path.insert(0,'src'); import youtube_auth as a; a.authorize_new_account('main', r'C:\path\to\client_secret.json')"
```

Each Google account you upload from must be added as a test user while the OAuth app is in Testing mode. Refresh tokens expire about every 7 days in that mode.

Each upload uses about 1,600 of the daily 10,000 YouTube API quota units.

## Tests

```powershell
pytest -v
```

## Project files

- `src/` application code
- `tests/` unit and round-trip tests
- `build/` PyInstaller spec and build script
- `PLAN.md` the design plan
- `progress.md` current status of each step

## Status

Encoding, decoding, the upload log, YouTube upload and download-decode, the viewer and the dashboard are working. Packaging as a standalone `.exe` is in progress.

## Licence

Private project. No licence granted.
