"""OAuth for uploads. Tokens live in the OS credential store (keyring), never in files."""
from __future__ import annotations

import json

import keyring
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SERVICE = "VideoVault"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


class AuthNeeded(Exception):
    """The account has to be connected (again)."""


def _store(account_label, creds):
    # The short-lived access token is left out: Windows caps one credential at 2560 bytes.
    keyring.set_password(SERVICE, account_label, creds.to_json(strip=["token"]))


def get_credentials(account_label):
    """Stored credentials, refreshed if needed. A network failure raises TransportError."""
    raw = keyring.get_password(SERVICE, account_label)
    if not raw:
        raise AuthNeeded("This account is not connected.")
    try:
        creds = Credentials.from_authorized_user_info(json.loads(raw), SCOPES)
        if not creds.valid:
            creds.refresh(Request())
            _store(account_label, creds)
    except (ValueError, RefreshError):
        raise AuthNeeded("Sign-in expired or was revoked. Connect the account again.") from None
    return creds


def authorize_new_account(account_label, client_secret_path):
    """Open the browser, ask for upload permission, store the token."""
    if not account_label:
        raise ValueError("Account label is empty.")
    flow = InstalledAppFlow.from_client_secrets_file(client_secret_path, SCOPES)
    creds = flow.run_local_server(port=0, timeout_seconds=300)
    if not creds.refresh_token:
        raise AuthNeeded("Google returned no refresh token.")
    _store(account_label, creds)


def disconnect(account_label):
    """Delete the stored token. Does nothing if there is none."""
    if keyring.get_password(SERVICE, account_label) is not None:
        keyring.delete_password(SERVICE, account_label)
