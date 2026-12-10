"""Resumable private upload with the YouTube Data API v3."""
from __future__ import annotations

import http.client
import json
import logging
import os
import time

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from youtube_auth import AuthNeeded, get_credentials

CHUNK_SIZE = 8 * 1024 * 1024
MAX_TITLE_LEN = 100
MAX_DESCRIPTION_LEN = 5000
BACKOFF = (2, 4, 8)
REQUEST_TIMEOUT = 60              # seconds per HTTP request; a stalled connection now fails
NETWORK_ERRORS = (OSError, http.client.HTTPException, httplib2.HttpLib2Error, TransportError)

log = logging.getLogger("video_vault.youtube_upload")


class QuotaExceeded(Exception):
    pass


class UploadError(Exception):
    pass


def _reason(exc):
    try:
        return str(json.loads(exc.content)["error"]["errors"][0]["reason"])
    except (ValueError, KeyError, IndexError, TypeError):
        return "unknown"


def upload_private(upload_path, title, description, account_label, progress=None,
                   privacy="private"):
    """Upload as a private video and return its ID. progress(bytes_sent, total_bytes)."""
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_LEN:
        raise UploadError("Title must be 1 to %d characters." % MAX_TITLE_LEN)
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LEN:
        raise UploadError("Description is limited to %d characters." % MAX_DESCRIPTION_LEN)
    if not os.path.isfile(upload_path):
        raise UploadError("Upload file not found.")
    total = os.path.getsize(upload_path)
    media = request = None
    failures = 0                      # consecutive; reset by every successful chunk
    try:
        while True:
            try:
                if request is None:
                    http = AuthorizedHttp(get_credentials(account_label),
                                          http=httplib2.Http(timeout=REQUEST_TIMEOUT))
                    youtube = build("youtube", "v3", http=http, cache_discovery=False)
                    media = MediaFileUpload(upload_path, mimetype="video/mp4",
                                            chunksize=CHUNK_SIZE, resumable=True)
                    request = youtube.videos().insert(
                        part="snippet,status",
                        body={"snippet": {"title": title, "description": description,
                                          "categoryId": "22"},
                              "status": {"privacyStatus": privacy}},
                        media_body=media)
                status, response = request.next_chunk()
            except HttpError as exc:      # error text is not reused: it holds the upload URL
                code, reason = int(exc.resp.status), _reason(exc)
                if code == 403 and reason == "quotaExceeded":
                    raise QuotaExceeded("YouTube API quota is used up. It resets at midnight "
                                        "Pacific time.") from None
                if code == 401:
                    raise AuthNeeded("YouTube refused the sign-in. Connect the account again.") from None
                if code < 500:
                    raise UploadError("YouTube rejected the upload (HTTP %d, %s)."
                                      % (code, reason)) from None
                problem = "HTTP %d (%s)" % (code, reason)
            except RefreshError:
                raise AuthNeeded("Sign-in expired. Connect the account again.") from None
            except NETWORK_ERRORS as exc:
                problem = "%s: %s" % (type(exc).__name__, exc)
            else:
                failures = 0
                if response is not None:
                    video_id = response.get("id")
                    if not video_id:
                        raise UploadError("YouTube did not return a video ID.")
                    print("Upload: %d/%d bytes (100%%) - confirmed by YouTube" % (total, total),
                          flush=True)
                    if progress:
                        progress(total, total)
                    return video_id
                sent = status.resumable_progress if status else 0
                print("Upload: %d/%d bytes (%d%%)" % (sent, total, sent * 100 // max(total, 1)),
                      flush=True)
                if progress:
                    progress(sent, total)
                continue
            if failures == len(BACKOFF):
                raise UploadError("Upload failed after %d retries. Last error: %s"
                                  % (failures, problem))
            log.warning("Upload retry %d/%d in %d s after: %s",
                        failures + 1, len(BACKOFF), BACKOFF[failures], problem)
            print("Upload retry %d/%d in %d s after: %s"
                  % (failures + 1, len(BACKOFF), BACKOFF[failures], problem), flush=True)
            time.sleep(BACKOFF[failures])
            failures += 1
    finally:
        if media is not None:
            media.stream().close()    # Windows cannot delete a file that is still open
