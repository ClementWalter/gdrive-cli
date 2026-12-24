#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click==8.5.0",
#     "google-api-python-client==2.201.0",
#     "google-auth-httplib2==0.4.4",
#     "google-auth-oauthlib==1.5.0",
#     "pymupdf==1.28.2",
#     "rich==15.0.0",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Google Drive gateway CLI — docs, sheets, files, chat, calendar, photos, with multi-account support.

Provides authenticated access to Google Drive, Docs, Sheets, Chat and Calendar via OAuth2.
Supports multiple Google accounts with per-account token storage.
"""

import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
import webbrowser
from datetime import datetime, time as time_cls, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# google-api-core warns about the Python end of life on every run, burying real errors on stderr.
warnings.filterwarnings("ignore", message="You are using a Python version", category=FutureWarning)

# Entry points may be symlinked into a shared bin directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gdrive_auth_store as auth_store
import gdrive_calendar as cal
import gdrive_photos as photos_api
import gdrive_setup as setup

import click
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google.oauth2 import service_account as sa_module
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from rich.console import Console
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

# Full Drive access (covers Docs export), full Sheets access, Google Chat read and post.
CHAT_SCOPES = [
    "https://www.googleapis.com/auth/chat.spaces.readonly",
    "https://www.googleapis.com/auth/chat.messages.readonly",
]
# Separate so tokens granted only the read scopes keep reading.
CHAT_SEND_SCOPES = ["https://www.googleapis.com/auth/chat.messages.create"]
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
    *CHAT_SCOPES,
    *CHAT_SEND_SCOPES,
    *cal.CALENDAR_SCOPES,
]

# Set in cli() — when True, never open a browser for OAuth.
_NON_INTERACTIVE = False

DEFAULT_FILE_FIELDS = (
    "id, name, mimeType, modifiedTime, createdTime, "
    "owners(displayName,emailAddress,me), sharedWithMeTime, webViewLink, parents"
)

MIME_ALIASES = {
    "spreadsheet": "application/vnd.google-apps.spreadsheet",
    "pdf": "application/pdf",
    "doc": "application/vnd.google-apps.document",
    "folder": "application/vnd.google-apps.folder",
}

# Repo root (PEP 723 script). Do not store secrets here — it is a git checkout.
SKILL_DIR = Path(__file__).resolve().parent
# Per-user config: tokens, account list, default account
CONFIG_DIR = Path.home() / ".config" / "gdrive-cli"
LEGACY_CONFIG_DIRS = (
    Path.home() / ".config" / "gdrive",
    Path.home() / ".config" / "gdrive-sheets-compute",
)

# Export formats for Google Docs
DOC_EXPORT_FORMATS = {
    "text": "text/plain",
    "markdown": "text/markdown",
    "html": "text/html",
}


# ---------------------------------------------------------------------------
# URL / ID parsing
# ---------------------------------------------------------------------------


def _parse_google_id(url_or_id: str) -> str:
    """Extract a Google Drive/Docs/Sheets file ID from a URL or bare ID.

    Supports common Google URL patterns:
      - https://docs.google.com/document/d/{ID}/edit
      - https://docs.google.com/spreadsheets/d/{ID}/edit
      - https://docs.google.com/presentation/d/{ID}/edit
      - https://drive.google.com/file/d/{ID}/view
      - https://drive.google.com/open?id={ID}
      - Plain ID string (no slashes)
    """
    if "/" not in url_or_id and "?" not in url_or_id:
        # Already a bare ID — no URL structure to parse
        return url_or_id

    # Most Google URLs use /d/{ID}/ pattern
    match = re.search(r"/d/([a-zA-Z0-9_-]+)", url_or_id)
    if match:
        return match.group(1)

    # Fallback: drive.google.com/open?id=... pattern
    parsed = urlparse(url_or_id)
    qs = parse_qs(parsed.query)
    if "id" in qs:
        return qs["id"][0]

    raise click.ClickException(f"Cannot extract file ID from: {url_or_id}")


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def _get_config() -> dict:
    """Read the config.json file, returning defaults if missing."""
    config_path = CONFIG_DIR / "config.json"
    if config_path.exists():
        return json.loads(config_path.read_text())
    return {"default_account": "default"}


def _save_config(config: dict) -> None:
    """Persist config.json to disk."""
    auth_store.save(CONFIG_DIR / "config.json", config, "gdrive-config", "default")


def _get_default_account() -> str:
    """Return the name of the default account from config."""
    return _get_config().get("default_account", "default")


def _token_path(account: str) -> Path:
    """Return the token file path for a named account."""
    if not account or account in (".", "..") or "/" in account or "\\" in account:
        raise click.ClickException("Invalid account name")
    return CONFIG_DIR / "accounts" / account / "token.json"


def _photos_token_path(account: str) -> Path:
    """The Photos token lives apart: its one scope never widens nor breaks the Drive token."""
    return _token_path(account).with_name("photos_token.json")


def _list_accounts() -> list[str]:
    """Return sorted list of account names that have a token.json."""
    accounts_dir = CONFIG_DIR / "accounts"
    if not accounts_dir.exists():
        return []
    return sorted(
        d.name
        for d in accounts_dir.iterdir()
        if d.is_dir() and (d / "token.json").exists()
    )


def _has_account_tokens(root: Path) -> bool:
    """True if root/accounts/<name>/token.json exists for any name."""
    accounts = root / "accounts"
    if not accounts.is_dir():
        return False
    return any(
        d.is_dir() and (d / "token.json").exists()
        for d in accounts.iterdir()
    )


def _copy_if_absent(src: Path, dst: Path) -> None:
    if not src.exists() or dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=True)


def _maybe_migrate_legacy_config() -> None:
    """Copy tokens from older config dirs into ~/.config/gdrive-cli.

    Sources, in order:
    1. ~/.config/gdrive/ (multi-account layout)
    2. ~/.config/gdrive-sheets-compute/ (single token.json)

    No-op once gdrive-cli already has at least one account token.
    """
    if _has_account_tokens(CONFIG_DIR):
        return

    for legacy in LEGACY_CONFIG_DIRS:
        if _has_account_tokens(legacy):
            logger.info("Migrating config from %s to %s", legacy, CONFIG_DIR)
            shutil.copytree(
                legacy / "accounts",
                CONFIG_DIR / "accounts",
                dirs_exist_ok=True,
            )
            _copy_if_absent(legacy / "config.json", CONFIG_DIR / "config.json")
            for src in legacy.glob("client_secret*.json"):
                _copy_if_absent(src, CONFIG_DIR / src.name)
            _copy_if_absent(
                legacy / "service_account.json",
                CONFIG_DIR / "service_account.json",
            )
            console.print(
                f"[green]Migrated credentials from {legacy} to {CONFIG_DIR}[/green]"
            )
            return

        legacy_token = legacy / "token.json"
        if legacy_token.exists():
            logger.info("Migrating config from %s to %s", legacy, CONFIG_DIR)
            dest = CONFIG_DIR / "accounts" / "default"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy_token, dest / "token.json")
            if not (CONFIG_DIR / "config.json").exists():
                _save_config({"default_account": "default"})
            console.print(
                f"[green]Migrated credentials from {legacy} to {CONFIG_DIR}[/green]"
            )
            return


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def _find_file(name: str) -> Path | None:
    """Find a credential file in skill dir or config dir."""
    for d in (SKILL_DIR, CONFIG_DIR):
        p = d / name
        if p.exists():
            return p
    return None


def _find_client_secret(account: str) -> Path | None:
    """Find the OAuth client secret to use for a named account.

    Each account may carry its own OAuth client, so different accounts can live
    in different Google Cloud projects (with their own enabled APIs and consent
    screens) without clobbering each other. Account-specific secrets take
    precedence over the shared client_secret.json.

    Resolution order:
    1. ~/.config/gdrive-cli/accounts/{account}/client_secret.json (per-account)
    2. client_secret_{account}.json in the config dir (or the repo, last resort)
    3. shared client_secret.json in the config dir (or the repo, last resort)
    """
    per_account = CONFIG_DIR / "accounts" / account / "client_secret.json"
    auth_store.restore(per_account, "gdrive-client", account)
    if per_account.exists():
        return per_account
    named = _find_file(f"client_secret_{account}.json")
    if named:
        return named
    shared = CONFIG_DIR / "client_secret.json"
    if account != "default":
        auth_store.restore(shared, "gdrive-client", "default")
    return _find_file("client_secret.json")


def _not_connected(account: str) -> str:
    """The next step for an account without a token, for Claude Desktop and for a terminal."""
    return (
        f"Google account '{account}' is not connected.\n"
        f"  In Claude: call the `connect` tool (account: {account}); the first time, call `google_setup` "
        f"for the Google Cloud steps.\n"
        f"  In a terminal: gdrive --account {account} connect"
    )


# email-cli shares the Google Cloud project and OAuth client with this CLI.
EMAIL_CONFIG_DIR = Path.home() / ".config" / "email-cli"


def _email_client_secret(account: str) -> Path | None:
    for path in (EMAIL_CONFIG_DIR / "accounts" / account / "client_secret.json",
                 EMAIL_CONFIG_DIR / "client_secret.json"):
        if path.is_file():
            return path
    return None


def _resolve_client(account: str, client_file: str | None = None, *, downloads: bool = False) -> tuple[dict, str, Path | None]:
    """The OAuth client for `connect`: (client document, where it came from, stored path or None).

    An explicit file wins, then the extension settings, then this CLI's stored
    clients, then email-cli's, then (for `connect` only) the newest JSON
    Google's "Download JSON" left in ~/Downloads.
    """
    if client_file:
        return setup.read_client_file(Path(client_file)), client_file, None
    from_env = setup.env_client()
    if from_env:
        return from_env[0], from_env[1], None
    stored = _find_client_secret(account)
    if stored:
        return setup.read_client_file(stored), str(stored), stored
    email = _email_client_secret(account)
    if email:
        return setup.read_client_file(email), f"Email extension ({email})", None
    download = setup.newest_download(Path.home()) if downloads else None
    if download:
        return setup.read_client_file(download), str(download), None
    raise setup.SetupError(
        "No Google OAuth client is configured. Call `google_setup` for the steps to create one "
        "(Desktop app client, Download JSON), then call `connect` again."
    )


def _store_client(client: dict) -> Path:
    """Keep the client where both this CLI and email-cli look for it, private like a token."""
    path = CONFIG_DIR / "client_secret.json"
    current = json.loads(path.read_text()) if path.is_file() else None
    if current != client:
        auth_store.save(path, client, "gdrive-client", "default")
    return path


def _get_credentials(
    account: str,
    login_hint: str | None = None,
    *,
    interactive: bool = False,
    force: bool = False,
) -> Credentials:
    """Load credentials for a named account.

    Resolution order:
    1. Cached OAuth2 token at ~/.config/gdrive-cli/accounts/{account}/token.json
    2. Interactive OAuth2 flow via client_secret.json (opens browser) — only
       when ``interactive=True`` (``gdrive auth login``)
    3. Service account fallback (GOOGLE_APPLICATION_CREDENTIALS env or local file)

    The login_hint parameter pre-selects the Google account in the browser
    consent screen, useful when the user has multiple Google accounts.
    """
    token_file = _token_path(account)
    creds = None

    if not force:
        auth_store.restore(token_file, "gdrive", account)

    # `gdrive auth login` always re-consents. Other commands reuse a valid token.
    # The token's own granted scopes: refreshing with more than were granted fails with invalid_scope.
    if not force and token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file))

    if creds and creds.expired and creds.refresh_token:
        # Token expired but we have a refresh token — try silent refresh
        try:
            creds.refresh(Request())
            _save_token(creds, account)
            return creds
        except Exception:
            logger.warning("Token refresh failed for account '%s'", account)
            creds = None
    elif creds and creds.valid:
        return creds

    if interactive and not _NON_INTERACTIVE:
        # Only `gdrive auth login` opens a browser. Other commands fail-loud.
        client_secret = _find_client_secret(account)
        if client_secret:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_secret), SCOPES
            )
            kwargs = {}
            if login_hint:
                kwargs["login_hint"] = login_hint
            creds = flow.run_local_server(port=0, **kwargs)
            _save_token(creds, account)
            return creds

    # Fall back to service account (limited to explicitly shared files)
    env_sa = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if env_sa and Path(env_sa).exists():
        logger.debug("Using service account from GOOGLE_APPLICATION_CREDENTIALS")
        return sa_module.Credentials.from_service_account_file(env_sa, scopes=SCOPES)

    sa_file = _find_file("service_account.json")
    if sa_file:
        logger.debug("Using service account from %s (limited to shared files)", sa_file)
        return sa_module.Credentials.from_service_account_file(
            str(sa_file), scopes=SCOPES
        )

    raise click.ClickException(_not_connected(account))


def _save_token(creds: Credentials, account: str) -> None:
    """Persist OAuth2 token to disk for a named account."""
    token_file = _token_path(account)
    auth_store.save(token_file, json.loads(creds.to_json()), "gdrive", account)


def _drive_service(account: str):
    """Build an authenticated Google Drive API v3 client."""
    return build("drive", "v3", credentials=_get_credentials(account))


def _friendly_http_error(exc: HttpError, account: str | None = None, api: str = "Google Drive API") -> str:
    """Turn a Google API HttpError into a one-screen CLI message."""
    message = getattr(exc, "reason", None) or str(exc)
    try:
        payload = json.loads(exc.content.decode("utf-8")) if exc.content else {}
        err = (payload.get("error") or {})
        details = err.get("details") or err.get("errors") or []
        reasons = [d.get("reason") for d in details if isinstance(d, dict)]
        message = err.get("message") or message
    except Exception:
        reasons = []
    account = account or _get_default_account()
    others = [a for a in _list_accounts() if a != account]
    if "accessNotConfigured" in reasons or "has not been used" in str(message):
        extra = ""
        if others:
            extra = (
                f"\n  This CLI is using account '{account}'. Other accounts:\n"
                + "\n".join(f"    gdrive --account {a} whoami" for a in others)
            )
        return (
            f"{api} is not enabled for the OAuth project behind "
            f"account '{account}'.\n"
            f"  {message}\n"
            f"{extra}"
        )
    return f"{api} error: {message}"


def _whoami(account: str) -> dict:
    """Return the local account name plus the Google identity for that token."""
    service = _drive_service(account)
    try:
        about = (
            service.about()
            .get(fields="user(displayName,emailAddress,permissionId,photoLink)")
            .execute()
        )
    except HttpError as exc:
        raise click.ClickException(_friendly_http_error(exc, account)) from exc
    user = about.get("user") or {}
    return {
        "account": account,
        "default": account == _get_default_account(),
        "email": user.get("emailAddress"),
        "displayName": user.get("displayName"),
        "permissionId": user.get("permissionId"),
        "photoLink": user.get("photoLink"),
    }


def _sheets_service(account: str):
    """Build an authenticated Google Sheets API v4 client."""
    return build("sheets", "v4", credentials=_get_credentials(account))


# ---------------------------------------------------------------------------
# Google Chat helpers
# ---------------------------------------------------------------------------

# Meet keeps an event's in-call chat in a Chat space named "<event title> - <date>"; the API has no other marker.
MEET_SPACE_NAME = re.compile(r" - (?:[A-Z][a-z]{2,4}\.? \d{1,2}|\d{1,2} [A-Za-z]{3,5}\.?)$")
# chat.google.com/room/ID, chat.google.com/u/0/app/chat/ID, mail.google.com/chat/u/0/#chat/space/ID; IDs are 11 chars.
CHAT_SPACE_URL = re.compile(r"(?:chat|mail)\.google\.com/\S*?(?:room|space|chat)/([A-Za-z0-9_-]{9,})")


def _chat_service(account: str, scopes: list[str] = CHAT_SCOPES):
    """Build an authenticated Google Chat API v1 client; old tokens lack some Chat scopes."""
    creds = _get_credentials(account)
    granted = set(getattr(creds, "scopes", None) or [])
    if isinstance(creds, Credentials) and not set(scopes) <= granted:
        raise click.ClickException(
            f"Account '{account}' was connected without this Google Chat access.\n"
            f"  Connect it again and tick the Google Chat boxes: gdrive --account {account} connect"
        )
    return build("chat", "v1", credentials=creds)


def _is_meet_space(space: dict) -> bool:
    return space.get("spaceType") == "SPACE" and bool(MEET_SPACE_NAME.search(space.get("displayName") or ""))


def _space_id(ref: str) -> str | None:
    """`spaces/ID`, a chat.google.com URL, or None when ref is a name to look up."""
    if ref.startswith("spaces/"):
        return ref
    match = CHAT_SPACE_URL.search(ref)
    return f"spaces/{match.group(1)}" if match else None


def _list_spaces(service) -> list[dict]:
    """Every space the user is a member of, most recently active first."""
    spaces, token = [], None
    while True:
        page = service.spaces().list(pageSize=1000, pageToken=token).execute()
        spaces += page.get("spaces", [])
        token = page.get("nextPageToken")
        if not token:
            break
    return sorted(spaces, key=lambda s: s.get("lastActiveTime") or "", reverse=True)


def _resolve_space(service, ref: str, latest: bool) -> dict:
    """A space from its ID, URL, or a case-insensitive part of its name."""
    space_id = _space_id(ref)
    if space_id:
        return service.spaces().get(name=space_id).execute()
    needle = ref.casefold()
    found = [s for s in _list_spaces(service) if needle in (s.get("displayName") or "").casefold()]
    exact = [s for s in found if (s.get("displayName") or "").casefold() == needle]
    found = exact or found
    if not found:
        raise click.ClickException(f"No Chat space name contains '{ref}'. List them with: gdrive chat spaces --query TEXT")
    if len(found) > 1 and not latest:
        names = "\n".join(f"  {s['name']}  {s.get('displayName')}" for s in found[:10])
        more = f"\n  ... {len(found) - 10} more" if len(found) > 10 else ""
        raise click.ClickException(
            f"{len(found)} spaces match '{ref}'; pass a space ID, a longer name, or --latest:\n{names}{more}"
        )
    return found[0]


def _list_messages(service, space: str, since: str | None, limit: int) -> list[dict]:
    """Messages oldest first; with a limit, the newest `limit` of them."""
    kwargs = {"parent": space, "pageSize": 1000}
    if since:
        kwargs["filter"] = f'createTime > "{_normalize_modified_after(since)}"'
    if limit:
        # Newest first so a limit keeps the end of the conversation.
        kwargs["orderBy"] = "createTime desc"
    messages, token = [], None
    while True:
        page = service.spaces().messages().list(pageToken=token, **kwargs).execute()
        messages += page.get("messages", [])
        token = page.get("nextPageToken")
        if not token or (limit and len(messages) >= limit):
            break
    if limit:
        messages = list(reversed(messages[:limit]))
    return messages


def _message_row(message: dict) -> dict:
    """The fields a reader needs from a Chat message."""
    sender = message.get("sender") or {}
    return {
        "name": message.get("name"),
        "createTime": message.get("createTime"),
        "sender": sender.get("displayName") or sender.get("name"),
        "email": sender.get("email"),
        "text": message.get("text") or "",
        # Meet recaps attach Drive files (Gemini notes, recordings) with an ID and no name.
        "attachments": [
            {"name": a.get("contentName"), "driveFileId": (a.get("driveDataRef") or {}).get("driveFileId")}
            for a in message.get("attachment") or []
        ],
        "thread": (message.get("thread") or {}).get("name"),
    }


# ---------------------------------------------------------------------------
# Drive helpers
# ---------------------------------------------------------------------------


def _escape_q(value: str) -> str:
    """Escape a value for a Drive v3 q= string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _normalize_modified_after(value: str) -> str:
    """Accept a date or datetime and return a Drive-legal ISO-8601 UTC string."""
    s = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return f"{s}T00:00:00Z"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", s):
        return s.replace(" ", "T") + "Z"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", s):
        return s
    raise click.ClickException(
        f"Invalid --modified-after '{value}'. Use ISO-8601 UTC with Z, "
        f"e.g. 2026-08-22T07:10:19Z"
    )


def _all_drives_kwargs(all_drives: bool) -> dict:
    if not all_drives:
        return {}
    return {
        "includeItemsFromAllDrives": True,
        "supportsAllDrives": True,
        "corpora": "allDrives",
    }


def _build_search_query(
    name: str | None,
    raw_q: str | None,
    full_text: str | None,
    modified_after: str | None,
    mime_type: str | None,
    include_trashed: bool,
) -> str:
    """Compose a Drive v3 q= filter from CLI flags.

    `--q` is ANDed with the other flags. `trashed = false` is added unless the
    raw query already mentions `trashed` or `--include-trashed` is set.
    """
    parts: list[str] = []
    if raw_q:
        parts.append(f"({raw_q})")
    if name:
        parts.append(f"name contains '{_escape_q(name)}'")
    if full_text:
        parts.append(f"fullText contains '{_escape_q(full_text)}'")
    if modified_after:
        parts.append(f"modifiedTime > '{_normalize_modified_after(modified_after)}'")
    if mime_type:
        parts.append(f"mimeType = '{mime_type}'")
    if not (raw_q or name or full_text):
        raise click.ClickException(
            "Provide a name, --q, or --full-text.\n"
            "  gdrive drive search budget\n"
            "  gdrive drive search "
            "--q \"fullText contains 'foo' and trashed = false\" --json --limit 0"
        )
    if not include_trashed and not (raw_q and "trashed" in raw_q):
        parts.append("trashed = false")
    return " and ".join(parts)


def _iter_files(
    service,
    q: str,
    *,
    all_drives: bool = True,
    max_results: int | None = None,
    fields: str = DEFAULT_FILE_FIELDS,
) -> list[dict]:
    """Page through files.list. max_results=None means unlimited."""
    results: list[dict] = []
    page_token = None
    extra = _all_drives_kwargs(all_drives)
    while True:
        page_size = 100
        if max_results is not None:
            remaining = max_results - len(results)
            if remaining <= 0:
                break
            page_size = min(100, remaining)
        resp = (
            service.files()
            .list(
                q=q,
                fields=f"nextPageToken, files({fields})",
                pageToken=page_token,
                pageSize=page_size,
                **extra,
            )
            .execute()
        )
        results.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
        if max_results is not None and len(results) >= max_results:
            break
    if max_results is not None:
        return results[:max_results]
    return results


def _list_comments(service, file_id: str) -> list[dict]:
    comments: list[dict] = []
    page_token = None
    while True:
        resp = (
            service.comments()
            .list(
                fileId=file_id,
                fields=(
                    "nextPageToken, comments(id,content,author,createdTime,"
                    "modifiedTime,resolved,quotedFileContent,"
                    "replies(id,content,author,createdTime,modifiedTime))"
                ),
                pageToken=page_token,
                pageSize=100,
                includeDeleted=False,
            )
            .execute()
        )
        comments.extend(resp.get("comments", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return comments


def _list_files(folder_id: str, account: str, mime_type: str | None = None) -> list[dict]:
    """List files in a Drive folder, optionally filtered by MIME type."""
    service = _drive_service(account)
    query = f"'{folder_id}' in parents and trashed = false"
    if mime_type:
        query += f" and mimeType = '{mime_type}'"
    return _iter_files(
        service,
        query,
        fields="id, name, mimeType, modifiedTime, size",
    )


def _download_file(file_id: str, output_path: str, account: str) -> str:
    """Download a Drive file to a local path.

    Returns the output path for chaining.
    """
    service = _drive_service(account)
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

    with open(output_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

    return output_path


def _extract_pdf_text(pdf_path: str) -> str:
    """Extract text from a local PDF using pymupdf.

    pymupdf handles most text-based PDFs well. For scanned/image PDFs,
    OCR (e.g. pytesseract) would be needed as a separate step.
    """
    import pymupdf

    doc = pymupdf.open(pdf_path)
    pages = []
    for page_num, page in enumerate(doc, start=1):
        text = page.get_text()
        if text.strip():
            pages.append(f"--- Page {page_num} ---\n{text}")
    doc.close()
    return "\n\n".join(pages)


def _download_and_extract_pdf(file_id: str, account: str) -> str:
    """Download a PDF from Drive and extract its text content."""
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        _download_file(file_id, tmp_path, account)
        return _extract_pdf_text(tmp_path)
    finally:
        os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Docs helpers
# ---------------------------------------------------------------------------


def _export_google_doc(file_id: str, mime_type: str, account: str) -> str:
    """Export a Google Docs document to the specified format via Drive API.

    Uses files.export() which works for any Google Workspace document
    (Docs, Sheets, Slides). The mime_type determines the output format.
    """
    service = _drive_service(account)
    content = service.files().export(fileId=file_id, mimeType=mime_type).execute()

    if isinstance(content, bytes):
        return content.decode("utf-8")
    return content


# ---------------------------------------------------------------------------
# CLI structure
# ---------------------------------------------------------------------------


@click.group(epilog="\b\nExamples:\n  gdrive drive search budget\n  gdrive --account foo docs read --url 'https://docs.google.com/document/d/ID/edit'\n  gdrive sheets read --spreadsheet-id ID --range 'Sheet1!A1:D10' --json")
@click.option("--debug", is_flag=True, help="Enable debug logging")
@click.option("--account", default=None, help="Account name (default: from config.json)")
@click.option(
    "--non-interactive/--interactive",
    "non_interactive",
    default=None,
    help="Never open a browser for OAuth (default: on when stdin is not a TTY)",
)
@click.pass_context
def cli(ctx, debug: bool, account: str | None, non_interactive: bool | None) -> None:
    """Google Drive gateway — docs, sheets, files, chat, calendar, multi-account."""
    global _NON_INTERACTIVE
    level = logging.DEBUG if debug else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")

    # Migrate legacy config on first run
    _maybe_migrate_legacy_config()

    if non_interactive is None:
        _NON_INTERACTIVE = not sys.stdin.isatty()
    else:
        _NON_INTERACTIVE = non_interactive

    ctx.ensure_object(dict)
    ctx.obj["account_flag"] = account
    ctx.obj["account"] = account or _get_default_account()
    ctx.obj["non_interactive"] = _NON_INTERACTIVE


def _login_account(account_name: str | None, account_flag: str | None) -> str:
    """Account slot for `auth login`.

    Bare `gdrive auth login` always writes the `default` slot. A named
    account requires `--account` (top-level or on `auth login`).
    `auth set-default` only affects other commands, not login.
    """
    return account_name or account_flag or "default"


@cli.command("whoami", epilog="\b\nExamples:\n  gdrive whoami\n  gdrive --account foo whoami --json")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def whoami(ctx, as_json: bool) -> None:
    """Print the Google identity for the current (or --account) token.

    Examples:
        gdrive whoami
        gdrive --account foo whoami --json
    """
    info = _whoami(ctx.obj["account"])
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return
    flag = " (default)" if info["default"] else ""
    email = info.get("email") or "?"
    name = info.get("displayName") or ""
    extra = f"  {name}" if name else ""
    console.print(f"{info['account']}{flag}  {email}{extra}")


# -- Auth subgroup ----------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive auth status\n  gdrive auth login --account foo --login-hint foo@example.com")
def auth() -> None:
    """Manage Google OAuth2 authentication."""


@auth.command("login", epilog="\b\nExamples:\n  gdrive auth login\n  gdrive auth login --account foo --login-hint foo@example.com")
@click.option("--account", "account_name", default=None, help="Account name to create/update")
@click.option("--login-hint", default=None, help="Email to pre-select in Google account chooser")
@click.pass_context
def auth_login(ctx, account_name: str | None, login_hint: str | None) -> None:
    """Authenticate with Google (opens browser).

    Creates a new named account or refreshes an existing one.
    Use --login-hint to pre-select the right Google account in the browser.
    Bare `gdrive auth login` always writes the `default` slot.
    """
    account = _login_account(account_name, ctx.obj.get("account_flag"))
    creds = _get_credentials(
        account, login_hint=login_hint, interactive=True, force=True
    )
    if not (creds and creds.valid):
        console.print("[red]Authentication failed.[/red]")
        return
    console.print(f"[green]Authenticated successfully (account: {account}).[/green]")
    try:
        info = _whoami(account)
    except click.ClickException as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        return
    email = info.get("email") or "?"
    name = info.get("displayName") or ""
    extra = f"  {name}" if name else ""
    flag = " (default)" if info["default"] else ""
    console.print(f"{info['account']}{flag}  {email}{extra}")


@auth.command("status", epilog="\b\nExamples:\n  gdrive auth status\n  gdrive auth status --account foo --json")
@click.option("--json", "as_json", is_flag=True)
@click.option("--account", "account_name", default=None)
@click.pass_context
def auth_status(ctx, as_json: bool, account_name: str | None) -> None:
    """Check current authentication status."""
    account = account_name or ctx.obj["account"]
    token_file = _token_path(account)

    if as_json:
        click.echo(json.dumps(auth_store.status(token_file, "gdrive", account)))
        return

    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file))
            if creds.valid:
                console.print(f"[green]OAuth2 ({account}): authenticated (token valid)[/green]")
                return
            elif creds.expired and creds.refresh_token:
                console.print(f"[yellow]OAuth2 ({account}): token expired (will auto-refresh)[/yellow]")
                return
            else:
                console.print(f"[red]OAuth2 ({account}): token invalid. {_not_connected(account)}[/red]")
        except Exception as exc:
            console.print(f"[red]OAuth2 ({account}): error reading token: {exc}[/red]")

    # Check service account fallback
    sa_file = _find_file("service_account.json")
    if sa_file:
        console.print(f"[yellow]Service account: {sa_file} (only sees shared files)[/yellow]")
        return

    console.print(f"[red]{_not_connected(account)}[/red]")


@auth.command("list", epilog="\b\nExamples:\n  gdrive accounts\n  gdrive accounts --json")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def auth_list(as_json: bool) -> None:
    """List the connected Google accounts and which one is the default."""
    accounts = _list_accounts()
    default = _get_default_account()

    if as_json:
        click.echo(json.dumps([{"account": name, "default": name == default} for name in accounts]))
        return
    if not accounts:
        console.print(f"[yellow]{_not_connected(default)}[/yellow]")
        return

    table = Table(title="Authenticated Accounts")
    table.add_column("Account", style="cyan")
    table.add_column("Default", style="green")
    table.add_column("Token", style="dim")

    for name in accounts:
        is_default = "yes" if name == default else ""
        table.add_row(name, is_default, str(_token_path(name)))

    console.print(table)


@auth.command("sync", epilog="\b\nExamples:\n  gdrive auth sync --account foo\n  gdrive auth sync --account foo --json")
@click.option("--account", "account_name", default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def auth_sync(ctx, account_name: str | None, as_json: bool) -> None:
    """Synchronize the selected Google account with the credential vault."""
    account = account_name or ctx.obj["account"]
    token = _token_path(account)
    auth_store.marker(token, ".signed-out").unlink(missing_ok=True)
    result = auth_store.sync(token, "gdrive", account)
    client = _find_client_secret(account)
    if client:
        auth_store.sync(client, "gdrive-client", account)
    auth_store.sync(CONFIG_DIR / "config.json", "gdrive-config", "default")
    click.echo(json.dumps(result) if as_json else f"{account}: {result['source']}")
    if result["pending"] or not result["configured"]:
        raise click.exceptions.Exit(3)


cli.add_command(auth_status, "auth-status")
cli.add_command(auth_sync, "auth-sync")


@auth.command("set-default", epilog="\b\nExamples:\n  gdrive set-default work")
@click.argument("account_name")
def auth_set_default(account_name: str) -> None:
    """Set the default account."""
    token_file = _token_path(account_name)
    if not token_file.exists():
        raise click.ClickException(
            _not_connected(account_name)
        )
    config = _get_config()
    config["default_account"] = account_name
    _save_config(config)
    console.print(f"[green]Default account set to '{account_name}'.[/green]")


@auth.command("logout", epilog="\b\nExamples:\n  gdrive --account foo auth logout")
@click.pass_context
def auth_logout(ctx) -> None:
    """Remove stored credentials for the current account."""
    account = ctx.obj["account"]
    token_file = _token_path(account)
    auth_store.write_private(auth_store.marker(token_file, ".signed-out"), {"signed_out": True})
    auth_store.marker(token_file, ".pending").unlink(missing_ok=True)
    if token_file.exists():
        token_file.unlink()
        console.print(f"[green]Credentials removed for account '{account}'.[/green]")
    else:
        console.print(f"[yellow]No stored credentials for account '{account}'.[/yellow]")


# Tool-callable names: MCP bridges hide everything under `auth`.
cli.add_command(auth_list, "accounts")
cli.add_command(auth_set_default, "set-default")

# -- Setup without a terminal ----------------------------------------------


@cli.command("google-setup", epilog="\b\nExamples:\n  gdrive google-setup")
def google_setup() -> None:
    """Step-by-step Google Cloud setup for Claude to walk the user through in Chrome.

    Starts with what is already configured (OAuth client, connected accounts),
    then the exact Google Cloud Console steps: project, APIs, Google Auth
    Platform (audience, test user, publishing), a Desktop app OAuth client and
    its JSON, then `connect`. One project and client serve Drive and Gmail.
    """
    account = click.get_current_context().obj["account"]
    try:
        client, label, _ = _resolve_client(account)
        project = client["installed"].get("project_id")
    except setup.SetupError:
        label = project = None
    click.echo(setup.guide(label, project, _list_accounts(), _email_client_secret(account)), nl=False)


def _connect_state(account: str, photos: bool = False) -> Path:
    return _token_path(account).with_name("photos_connect.json" if photos else "connect.json")


def _connect_helper(account: str, client_file: str, login_hint: str | None, photos: bool = False) -> None:
    """Serve the consent redirect, then store the token; progress goes to the state file."""
    state = _connect_state(account, photos)

    def report(status: str, **fields) -> None:
        auth_store.write_private(state, {"status": status, "account": account, **fields})

    try:
        creds = setup.consent(setup.read_client_file(Path(client_file)), photos_api.PHOTOS_SCOPES if photos else SCOPES,
                              report, login_hint=login_hint)
        if photos:
            auth_store.save(_photos_token_path(account), json.loads(creds.to_json()), "gdrive-photos", account)
            report("connected")
            return
        _save_token(creds, account)
        # The first account connected becomes the one tools use without --account.
        if _get_default_account() not in _list_accounts():
            config = _get_config()
            config["default_account"] = account
            _save_config(config)
        try:
            email = _whoami(account).get("email")
        except click.ClickException:
            email = None
        report("connected", email=email)
    except Exception as exc:  # The spawning command reads the outcome from the state file.
        message = str(exc) if isinstance(exc, setup.SetupError) else f"Google sign-in failed ({exc.__class__.__name__}: {exc})."
        report("error", error=message)


@cli.command("connect", epilog="\b\nExamples:\n  gdrive connect\n  gdrive connect --account work --login-hint me@company.com\n  gdrive connect --photos --wait 120\n  gdrive connect --client-file ~/Downloads/client_secret_123.apps.googleusercontent.com.json --wait 120")
@click.option("--account", "account_name", default=None, help="Account slot to connect (default: the current account).")
@click.option("--login-hint", default=None, help="Google address to pre-select on the sign-in page.")
@click.option("--client-file", default=None, help="Path to the OAuth client JSON from Google's Download JSON (default: extension settings, the stored client, else the newest client_secret_*.json in ~/Downloads).")
@click.option("--wait", "wait_seconds", type=click.IntRange(0, setup.CONSENT_SECONDS), default=0, show_default=True, help="Seconds to wait for the user to finish signing in; 0 returns as soon as the page is open.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
@click.option("--photos", is_flag=True, help="Give access to picked Google Photos instead: a sign-in and token of its own.")
@click.option("--helper", is_flag=True, hidden=True, help="Serve the sign-in redirect in this process.")
@click.pass_context
def connect(ctx, account_name: str | None, login_hint: str | None, client_file: str | None,
            wait_seconds: int, as_json: bool, photos: bool, helper: bool) -> None:
    """Connect a Google account: opens Google's sign-in page in the browser; no terminal needed.

    The user picks the account and ticks every access box; the token is then
    stored for this account (private file). Returns as soon as the page is open
    (or after --wait seconds); check with `whoami`. The page answers for 5 minutes.
    Needs a Desktop app OAuth client: see `google-setup`.
    """
    account = account_name or ctx.obj["account"]
    if helper:
        _connect_helper(account, client_file, login_hint, photos)
        return
    try:
        client, label, stored = _resolve_client(account, client_file, downloads=True)
    except setup.SetupError as exc:
        raise click.ClickException(str(exc)) from exc
    stored = stored or _store_client(client)
    state = _connect_state(account, photos)
    state.unlink(missing_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), "--account", account, "connect", "--helper",
               "--client-file", str(stored)] + (["--login-hint", login_hint] if login_hint else []) + (["--photos"] if photos else [])
    # Detached so the redirect listener outlives this command, which an MCP client waits on.
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    start = time.monotonic()
    while True:
        result = json.loads(state.read_text()) if state.exists() else {}
        elapsed = time.monotonic() - start
        # The helper gets 15 s to open the page; --wait then bounds the wait for the user.
        if result.get("status") in ("connected", "error") or (result and elapsed >= wait_seconds) or (not result and elapsed >= 15):
            break
        time.sleep(0.2)
    if not result:
        raise click.ClickException(f"The sign-in helper did not start; run `gdrive --account {account} connect --helper --client-file {stored}` to see why.")
    if result["status"] == "error":
        raise click.ClickException(result["error"])
    result["client"] = label
    if as_json:
        click.echo(json.dumps(result))
    elif result["status"] == "connected":
        click.echo(f"Connected {result.get('email') or account} as account '{account}'.")
    else:
        click.echo(
            f"A Google sign-in page opened in the browser ({result['url']}). The user picks their Google account, "
            "clicks Advanced → Go to ... (unsafe) if Google warns the app is unverified, ticks every access box and "
            "clicks Continue. Then "
            + ("pick photos with `photos pick`." if photos else "check with `whoami`.")
        )


@cli.command("disconnect", epilog="\b\nExamples:\n  gdrive disconnect --account work\n  gdrive disconnect --account work --yes")
@click.option("--account", "account_name", default=None, help="Account to disconnect (default: the current account).")
@click.option("--yes", is_flag=True, help="Remove the token; without it, only say what would be removed.")
@click.pass_context
def disconnect(ctx, account_name: str | None, yes: bool) -> None:
    """Forget the stored Google token of one account on this computer (dry run unless --yes)."""
    account = account_name or ctx.obj["account"]
    if not yes:
        click.echo(f"Would remove the stored Google token of account '{account}'. Re-run with --yes.")
        return
    ctx.obj["account"] = account
    ctx.invoke(auth_logout)
    token = _photos_token_path(account)
    if token.exists():
        auth_store.write_private(auth_store.marker(token, ".signed-out"), {"signed_out": True})
        auth_store.marker(token, ".pending").unlink(missing_ok=True)
        token.unlink()


# -- Docs subgroup ----------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive docs read --url 'https://docs.google.com/document/d/ID/edit'")
def docs() -> None:
    """Google Docs operations."""


@docs.command("read", epilog="\b\nExamples:\n  gdrive docs read --url 'https://docs.google.com/document/d/ID/edit'\n  gdrive docs read --doc-id ID --format markdown > doc.md")
@click.option("--doc-id", default=None, help="Google Doc ID")
@click.option("--url", default=None, help="Full Google Docs URL")
@click.option(
    "--format",
    "output_format",
    default="text",
    type=click.Choice(["text", "markdown", "html"]),
    help="Export format (default: text)",
)
@click.pass_context
def docs_read(ctx, doc_id: str | None, url: str | None, output_format: str) -> None:
    """Read a Google Doc's content.

    Accepts either --doc-id or --url (which extracts the ID automatically).
    Uses the Drive API's export endpoint to retrieve the document content.
    """
    if not doc_id and not url:
        raise click.ClickException("Provide either --doc-id or --url")

    file_id = _parse_google_id(url) if url else doc_id
    account = ctx.obj["account"]
    mime_type = DOC_EXPORT_FORMATS[output_format]

    try:
        content = _export_google_doc(file_id, mime_type, account)
    except Exception:
        # Markdown export may not be available — fall back to plain text
        if output_format == "markdown":
            logger.warning("Markdown export failed, falling back to plain text")
            content = _export_google_doc(file_id, "text/plain", account)
        else:
            raise

    console.print(content)


# -- Drive subgroup ---------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive drive search budget --type spreadsheet\n  gdrive drive get FILE_ID --json")
def drive() -> None:
    """Google Drive operations."""


@drive.command("ls", epilog="\b\nExamples:\n  gdrive drive ls --folder-id FOLDER_ID\n  gdrive drive ls --folder-id FOLDER_ID --mime-type application/pdf --json")
@click.option("--folder-id", required=True, help="Drive folder ID")
@click.option("--mime-type", default=None, help="Filter by MIME type (e.g. application/pdf)")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def drive_ls(ctx, folder_id: str, mime_type: str | None, as_json: bool) -> None:
    """List files in a Drive folder.

    Examples:
        drive ls --folder-id 1AbC...
        drive ls --folder-id 1AbC... --mime-type application/pdf --json
    """
    account = ctx.obj["account"]
    files = _list_files(folder_id, account, mime_type)

    if as_json:
        click.echo(json.dumps({"q": f"'{folder_id}' in parents", "n": len(files), "files": files}, indent=2))
        return

    if not files:
        console.print("[yellow]No files found.[/yellow]")
        return

    table = Table(title=f"Files in {folder_id}")
    table.add_column("Name", style="cyan")
    table.add_column("ID", style="dim")
    table.add_column("Type", style="green")
    table.add_column("Modified", style="yellow")

    for f in files:
        table.add_row(
            f["name"],
            f["id"],
            f.get("mimeType", ""),
            f.get("modifiedTime", ""),
        )

    console.print(table)


@drive.command("search", epilog="\b\nExamples:\n  gdrive drive search budget\n  gdrive drive search invoices --type pdf --limit 50\n  gdrive drive search --full-text foo --type doc --modified-after 2026-01-01 --json --limit 0\n  gdrive drive search --q \"name contains 'foo' and trashed = false\" --json")
@click.argument("query", required=False, default=None)
@click.option(
    "--q",
    "raw_q",
    default=None,
    help="Raw Drive v3 q= filter. Combined with other flags via AND.",
)
@click.option("--full-text", default=None, help="Adds fullText contains '…'")
@click.option(
    "--modified-after",
    default=None,
    help="ISO-8601 UTC (Z required or normalized). Adds modifiedTime > '…'",
)
@click.option(
    "--type",
    "file_type",
    default=None,
    type=click.Choice(["spreadsheet", "pdf", "doc", "folder", "any"]),
    help="Filter by file type (default: any)",
)
@click.option("--mime-type", default=None, help="Raw MIME type (overrides --type)")
@click.option("--include-trashed", is_flag=True, help="Do not add trashed = false")
@click.option(
    "--all-drives/--no-all-drives",
    default=True,
    help="Search My Drive + shared drives (default: on)",
)
@click.option(
    "--limit",
    "max_results",
    default=20,
    help="Max results. 0 = unlimited",
)
@click.option("--json", "as_json", is_flag=True, help="Emit {q, n, files} JSON")
@click.pass_context
def drive_search(
    ctx,
    query: str | None,
    raw_q: str | None,
    full_text: str | None,
    modified_after: str | None,
    file_type: str | None,
    mime_type: str | None,
    include_trashed: bool,
    all_drives: bool,
    max_results: int,
    as_json: bool,
) -> None:
    """Search Drive files by name, body, or a raw Drive v3 q= filter.

    Shared drives are included by default. `--limit 0` pages until empty.

    Examples:
        drive search budget
        drive search "tax 2024" --type spreadsheet
        drive search --full-text foo --type doc --modified-after 2026-01-01T00:00:00Z --json --limit 0
        drive search --q "(name contains 'foo' or name contains 'bar') and modifiedTime > '2026-01-01T00:00:00Z' and trashed = false" --json --limit 0
    """
    resolved_mime = mime_type
    if not resolved_mime and file_type and file_type != "any":
        resolved_mime = MIME_ALIASES[file_type]

    q = _build_search_query(
        name=query,
        raw_q=raw_q,
        full_text=full_text,
        modified_after=modified_after,
        mime_type=resolved_mime,
        include_trashed=include_trashed,
    )
    account = ctx.obj["account"]
    service = _drive_service(account)
    limit = None if max_results == 0 else max_results
    results = _iter_files(service, q, all_drives=all_drives, max_results=limit)

    if as_json:
        click.echo(json.dumps({"q": q, "n": len(results), "files": results}, indent=2))
        return

    if not results:
        console.print(f"[yellow]No files matching '{query or q}' found.[/yellow]")
        return

    table = Table(title=f"Search: '{query or q}' ({len(results)} results)")
    table.add_column("Name", style="cyan")
    table.add_column("ID", style="dim")
    table.add_column("Type", style="green")
    table.add_column("Modified", style="yellow")

    type_labels = {
        "application/vnd.google-apps.spreadsheet": "Sheet",
        "application/vnd.google-apps.document": "Doc",
        "application/vnd.google-apps.folder": "Folder",
        "application/vnd.google-apps.presentation": "Slides",
        "application/pdf": "PDF",
    }

    for f in results:
        mime = f.get("mimeType", "")
        table.add_row(
            f["name"],
            f["id"],
            type_labels.get(mime, mime.split("/")[-1] if mime else ""),
            f.get("modifiedTime", "")[:10],
        )

    console.print(table)


@drive.command("get", epilog="\b\nExamples:\n  gdrive drive get FILE_ID --json\n  gdrive drive get 'https://docs.google.com/document/d/ID/edit' --permissions --json")
@click.argument("file")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--permissions", "with_permissions", is_flag=True, help="Include sharing ACL")
@click.pass_context
def drive_get(ctx, file: str, as_json: bool, with_permissions: bool) -> None:
    """Get metadata (and optional permissions) for a file ID or URL.

    Examples:
        drive get 1AbC... --json
        drive get "https://docs.google.com/document/d/1AbC.../edit" --permissions --json
    """
    file_id = _parse_google_id(file)
    account = ctx.obj["account"]
    service = _drive_service(account)
    fields = DEFAULT_FILE_FIELDS + ", size, md5Checksum, sharingUser, capabilities"
    if with_permissions:
        fields += ", permissions(id,type,role,emailAddress,domain,displayName,allowFileDiscovery)"
    meta = (
        service.files()
        .get(fileId=file_id, fields=fields, supportsAllDrives=True)
        .execute()
    )
    if as_json:
        click.echo(json.dumps(meta, indent=2))
        return

    table = Table(title=meta.get("name") or file_id)
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    owners = ", ".join(
        o.get("emailAddress") or o.get("displayName") or "?"
        for o in meta.get("owners", [])
    )
    rows = [
        ("id", meta.get("id", "")),
        ("mimeType", meta.get("mimeType", "")),
        ("modifiedTime", meta.get("modifiedTime", "")),
        ("owners", owners),
        ("sharedWithMeTime", meta.get("sharedWithMeTime", "")),
        ("webViewLink", meta.get("webViewLink", "")),
    ]
    for key, value in rows:
        table.add_row(key, str(value))
    console.print(table)
    if with_permissions:
        perms = meta.get("permissions") or []
        ptable = Table(title="Permissions")
        ptable.add_column("email/type")
        ptable.add_column("role")
        for p in perms:
            who = p.get("emailAddress") or p.get("domain") or p.get("type", "")
            ptable.add_row(who, p.get("role", ""))
        console.print(ptable)


@drive.command("comments", epilog="\b\nExamples:\n  gdrive drive comments FILE_ID --json")
@click.argument("file")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def drive_comments(ctx, file: str, as_json: bool) -> None:
    """List comments and replies on a file ID or URL.

    Examples:
        drive comments 1AbC... --json
        drive comments "https://docs.google.com/document/d/1AbC.../edit"
    """
    file_id = _parse_google_id(file)
    account = ctx.obj["account"]
    service = _drive_service(account)
    comments = _list_comments(service, file_id)
    if as_json:
        click.echo(json.dumps({"id": file_id, "n": len(comments), "comments": comments}, indent=2))
        return
    if not comments:
        console.print("[yellow]No comments.[/yellow]")
        return
    for c in comments:
        author = (c.get("author") or {}).get("displayName", "?")
        resolved = " [resolved]" if c.get("resolved") else ""
        console.print(f"[cyan]{author}[/cyan] {c.get('createdTime', '')}{resolved}")
        console.print(c.get("content") or "")
        for r in c.get("replies") or []:
            rauthor = (r.get("author") or {}).get("displayName", "?")
            console.print(f"  [dim]{rauthor}[/dim] {r.get('content') or ''}")
        console.print()


@drive.command("download", epilog="\b\nExamples:\n  gdrive drive download --file-id FILE_ID --output /tmp/file.pdf")
@click.option("--file-id", required=True, help="Drive file ID")
@click.option("--output", "-o", required=True, help="Local output path")
@click.pass_context
def drive_download(ctx, file_id: str, output: str) -> None:
    """Download a file from Drive."""
    account = ctx.obj["account"]
    path = _download_file(file_id, output, account)
    console.print(f"[green]Downloaded to {path}[/green]")


@drive.command("rename", epilog="\b\nExamples:\n  gdrive drive rename FILE_ID 'New title' --json")
@click.argument("file_id")
@click.argument("new_title")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def drive_rename(ctx, file_id: str, new_title: str, as_json: bool) -> None:
    """Rename a Drive file in place (changes its title/name, same file ID/URL).

    Only the title metadata changes — the file, its ID, and its share links are
    unchanged. Requires write access to the file.

    Examples:
        drive rename 1AbC... "foo bar notes"
    """
    account = ctx.obj["account"]
    service = _drive_service(account)
    before = (
        service.files()
        .get(fileId=file_id, fields="id, name", supportsAllDrives=True)
        .execute()
    )
    updated = (
        service.files()
        .update(
            fileId=file_id,
            body={"name": new_title},
            fields="id, name",
            supportsAllDrives=True,
        )
        .execute()
    )
    if as_json:
        console.print_json(
            data={"id": updated["id"], "old": before.get("name"), "new": updated["name"]}
        )
    else:
        console.print(
            f"[green]Renamed[/green] {file_id}\n  [dim]{before.get('name')}[/dim]\n  → [cyan]{updated['name']}[/cyan]"
        )


@drive.command("import", epilog="\b\nExamples:\n  gdrive drive import --input notes.md --title 'Notes'\n  gdrive drive import -i table.csv --type sheet --parent-id FOLDER_ID")
@click.option("--input", "-i", "input_path", required=True, help="Local file to import (html, md, docx, txt, csv)")
@click.option("--title", default=None, help="Title for the created file (defaults to the input filename)")
@click.option(
    "--type",
    "google_type",
    type=click.Choice(["doc", "sheet", "slides"]),
    default="doc",
    help="Target native Google type (default: doc)",
)
@click.option("--parent-id", default=None, help="Destination folder ID (default: My Drive root)")
@click.pass_context
def drive_import(ctx, input_path: str, title: str | None, google_type: str, parent_id: str | None) -> None:
    """Upload a local file and convert it to a native Google Doc/Sheet/Slides.

    Drive performs the format conversion on import, so a styled .html or .docx
    becomes a real Google Doc (headings, tables, shaded cells all preserved).
    """
    account = ctx.obj["account"]
    src = Path(input_path)
    if not src.exists():
        raise click.ClickException(f"Input file not found: {src}")

    # Source MIME by extension; Drive converts these into the target Google type.
    source_mimes = {
        ".html": "text/html",
        ".htm": "text/html",
        ".md": "text/markdown",
        ".txt": "text/plain",
        ".csv": "text/csv",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".rtf": "application/rtf",
    }
    target_mimes = {
        "doc": "application/vnd.google-apps.document",
        "sheet": "application/vnd.google-apps.spreadsheet",
        "slides": "application/vnd.google-apps.presentation",
    }
    source_mime = source_mimes.get(src.suffix.lower())
    if not source_mime:
        raise click.ClickException(
            f"Unsupported input extension '{src.suffix}'. Supported: {', '.join(sorted(source_mimes))}"
        )

    service = _drive_service(account)
    body = {"name": title or src.stem, "mimeType": target_mimes[google_type]}
    if parent_id:
        body["parents"] = [parent_id]
    media = MediaFileUpload(str(src), mimetype=source_mime, resumable=False)
    created = service.files().create(body=body, media_body=media, fields="id,name,mimeType").execute()
    url_kind = {"doc": "document", "sheet": "spreadsheets", "slides": "presentation"}[google_type]
    console.print(f"[green]Created {created['name']}[/green]")
    console.print(f"https://docs.google.com/{url_kind}/d/{created['id']}/edit")


@drive.command("extract-pdf", epilog="\b\nExamples:\n  gdrive drive extract-pdf --file-id FILE_ID")
@click.option("--file-id", required=True, help="Drive PDF file ID")
@click.pass_context
def drive_extract_pdf(ctx, file_id: str) -> None:
    """Download a PDF from Drive and extract its text."""
    account = ctx.obj["account"]
    text = _download_and_extract_pdf(file_id, account)
    console.print(text)


@drive.command("extract-pdfs", epilog="\b\nExamples:\n  gdrive drive extract-pdfs --folder-id FOLDER_ID")
@click.option("--folder-id", required=True, help="Drive folder ID containing PDFs")
@click.pass_context
def drive_extract_pdfs(ctx, folder_id: str) -> None:
    """Extract text from all PDFs in a Drive folder."""
    account = ctx.obj["account"]
    files = _list_files(folder_id, account, mime_type="application/pdf")

    if not files:
        console.print("[yellow]No PDFs found in folder.[/yellow]")
        return

    for f in files:
        console.rule(f"[bold]{f['name']}[/bold]")
        try:
            text = _download_and_extract_pdf(f["id"], account)
            console.print(text)
        except Exception as exc:
            console.print(f"[red]Error extracting {f['name']}: {exc}[/red]")


# -- Sheets subgroup --------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive sheets info --spreadsheet-id ID\n  gdrive sheets read --spreadsheet-id ID --range 'Sheet1!A1:D10' --json")
def sheets() -> None:
    """Google Sheets operations."""


@sheets.command("info", epilog="\b\nExamples:\n  gdrive sheets info --spreadsheet-id ID")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.pass_context
def sheets_info(ctx, spreadsheet_id: str) -> None:
    """Get spreadsheet metadata (sheet names, grid dimensions)."""
    account = ctx.obj["account"]
    service = _sheets_service(account)
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()

    table = Table(title=meta.get("properties", {}).get("title", "Spreadsheet"))
    table.add_column("Sheet", style="cyan")
    table.add_column("ID", style="dim")
    table.add_column("Rows", style="green")
    table.add_column("Cols", style="green")

    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        grid = props.get("gridProperties", {})
        table.add_row(
            props.get("title", ""),
            str(props.get("sheetId", "")),
            str(grid.get("rowCount", "")),
            str(grid.get("columnCount", "")),
        )

    console.print(table)


@sheets.command("read", epilog="\b\nExamples:\n  gdrive sheets read --spreadsheet-id ID --range 'Sheet1!A1:D10'\n  gdrive sheets read --spreadsheet-id ID --range 'Sheet1!A1:D10' --formulas --json")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--range", "cell_range", required=True, help="A1 range notation (e.g. Sheet1!A1:D10)")
# --json matches every other command; --json-output stays for existing callers.
@click.option("--json", "--json-output", "json_output", is_flag=True, help="Output as JSON instead of table")
@click.option(
    "--formulas",
    is_flag=True,
    help="Return the underlying formulas instead of their computed values",
)
@click.pass_context
def sheets_read(
    ctx, spreadsheet_id: str, cell_range: str, json_output: bool, formulas: bool
) -> None:
    """Read values from a spreadsheet range.

    By default a cell driven by a formula reads back as whatever the formula
    evaluates to — so a formula yielding "" is indistinguishable from an empty
    cell. Pass --formulas before overwriting a range to see what is really there.
    """
    account = ctx.obj["account"]
    service = _sheets_service(account)
    result = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=cell_range,
            valueRenderOption="FORMULA" if formulas else "FORMATTED_VALUE",
        )
        .execute()
    )

    values = result.get("values", [])

    if json_output:
        console.print_json(json.dumps(values, indent=2))
        return

    if not values:
        console.print("[yellow]No data found.[/yellow]")
        return

    # Render as rich table — first row as headers if it looks like headers
    table = Table(title=cell_range)
    if values:
        for col_idx in range(len(values[0])):
            table.add_column(values[0][col_idx] if col_idx < len(values[0]) else "")
        for row in values[1:]:
            # Pad short rows with empty strings
            padded = row + [""] * (len(values[0]) - len(row))
            table.add_row(*[str(v) for v in padded])

    console.print(table)


@sheets.command("write", epilog="\b\nExamples:\n  gdrive sheets write --spreadsheet-id ID --range 'Sheet1!A1' --values '[[\"Name\",\"Amount\"],[\"Alice\",100]]'")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--range", "cell_range", required=True, help="A1 range notation")
@click.option("--values", required=True, help="JSON 2D array of values")
@click.option(
    "--input-option",
    default="USER_ENTERED",
    type=click.Choice(["RAW", "USER_ENTERED"]),
    help="How to interpret input (USER_ENTERED parses formulas)",
)
@click.pass_context
def sheets_write(
    ctx, spreadsheet_id: str, cell_range: str, values: str, input_option: str
) -> None:
    """Write values to a spreadsheet range.

    Values starting with '=' are interpreted as formulas when input-option
    is USER_ENTERED (the default).
    """
    account = ctx.obj["account"]
    service = _sheets_service(account)
    parsed_values = json.loads(values)

    result = (
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=cell_range,
            valueInputOption=input_option,
            body={"values": parsed_values},
        )
        .execute()
    )

    updated = result.get("updatedCells", 0)
    console.print(f"[green]Updated {updated} cells in {cell_range}[/green]")


@sheets.command("write-formula", epilog="\b\nExamples:\n  gdrive sheets write-formula --spreadsheet-id ID --range 'Sheet1!B2' --formula '=SUM(C2:C10)'")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--range", "cell_range", required=True, help="Target cell (e.g. Sheet1!B2)")
@click.option("--formula", required=True, help="Formula string (e.g. =SUM(A1:A10))")
@click.pass_context
def sheets_write_formula(ctx, spreadsheet_id: str, cell_range: str, formula: str) -> None:
    """Write a single formula to a cell."""
    account = ctx.obj["account"]
    service = _sheets_service(account)

    # USER_ENTERED tells Sheets to interpret '=' as formula
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=cell_range,
        valueInputOption="USER_ENTERED",
        body={"values": [[formula]]},
    ).execute()

    console.print(f"[green]Formula written to {cell_range}[/green]")


@sheets.command("batch-write", epilog="\b\nExamples:\n  gdrive sheets batch-write --spreadsheet-id ID --data '[{\"range\":\"Sheet1!A1\",\"values\":[[\"hello\"]]}]'")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option(
    "--data",
    required=True,
    help='JSON array of {range, values} objects',
)
@click.option(
    "--input-option",
    default="USER_ENTERED",
    type=click.Choice(["RAW", "USER_ENTERED"]),
    help="How to interpret input",
)
@click.pass_context
def sheets_batch_write(ctx, spreadsheet_id: str, data: str, input_option: str) -> None:
    """Write to multiple ranges in a single API call.

    Batch operations are preferred over many single writes to stay
    within Google API rate limits.
    """
    account = ctx.obj["account"]
    service = _sheets_service(account)
    parsed_data = json.loads(data)

    result = (
        service.spreadsheets()
        .values()
        .batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "valueInputOption": input_option,
                "data": parsed_data,
            },
        )
        .execute()
    )

    total = result.get("totalUpdatedCells", 0)
    console.print(f"[green]Batch updated {total} cells across {len(parsed_data)} ranges[/green]")


def _a1_to_grid_range(service, spreadsheet_id: str, cell_range: str) -> dict:
    """Turn "\'Tab\'!B2:D10" into the GridRange that batchUpdate requests need.

    The Sheets API exposes no A1 resolver, so the tab title is looked up against
    the spreadsheet's own metadata rather than assumed to be the first sheet.
    """
    tab, _, span = cell_range.rpartition("!")
    tab = tab.strip().strip("'")
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheets_meta = [s["properties"] for s in meta.get("sheets", [])]
    if tab:
        match = [s for s in sheets_meta if s["title"] == tab]
        if not match:
            raise click.ClickException(
                f"no sheet named {tab!r}; have {', '.join(s['title'] for s in sheets_meta)}"
            )
        props = match[0]
    else:
        props = sheets_meta[0]

    def split(ref: str) -> tuple[str, str]:
        letters = "".join(c for c in ref if c.isalpha())
        digits = "".join(c for c in ref if c.isdigit())
        return letters.upper(), digits

    def col_index(letters: str) -> int:
        index = 0
        for char in letters:
            index = index * 26 + (ord(char) - ord("A") + 1)
        return index - 1

    start_ref, _, end_ref = span.partition(":")
    end_ref = end_ref or start_ref
    start_col, start_row = split(start_ref)
    end_col, end_row = split(end_ref)

    grid = {"sheetId": props["sheetId"]}
    # An omitted bound means "to the edge of the grid", matching A1 semantics
    # like G23:G — so the key is left out rather than defaulted to zero.
    if start_row:
        grid["startRowIndex"] = int(start_row) - 1
    if end_row:
        grid["endRowIndex"] = int(end_row)
    if start_col:
        grid["startColumnIndex"] = col_index(start_col)
    if end_col:
        grid["endColumnIndex"] = col_index(end_col) + 1
    return grid


@sheets.command("clear", epilog="\b\nExamples:\n  gdrive sheets clear --spreadsheet-id ID --range 'Sheet1!A2:D50'")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--range", "cell_range", required=True, help="A1 range notation")
@click.pass_context
def sheets_clear(ctx, spreadsheet_id: str, cell_range: str) -> None:
    """Empty the values in a range, leaving formatting alone.

    Only values go: a cleared cell keeps its wrapping, alignment and borders, so
    this is the counterpart to `write`, not a way to reset a range's look.
    """
    service = _sheets_service(ctx.obj["account"])
    result = (
        service.spreadsheets()
        .values()
        .clear(spreadsheetId=spreadsheet_id, range=cell_range, body={})
        .execute()
    )
    console.print(f"[green]Cleared {result.get('clearedRange', cell_range)}[/green]")


@sheets.command("insert-rows", epilog="\b\nExamples:\n  gdrive sheets insert-rows --spreadsheet-id ID --tab Sheet1 --before 5 --count 2")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--tab", required=True, help="Sheet/tab title")
@click.option("--before", required=True, type=int, help="1-indexed row the new rows land above")
@click.option("--count", default=1, show_default=True, type=int, help="How many rows to insert")
@click.option(
    "--inherit/--no-inherit",
    default=True,
    show_default=True,
    help="Copy formatting and data validation from the row above",
)
@click.pass_context
def sheets_insert_rows(
    ctx, spreadsheet_id: str, tab: str, before: int, count: int, inherit: bool
) -> None:
    """Insert blank rows, shifting everything below them down.

    Formulas elsewhere in the spreadsheet that point at the shifted cells follow
    them, but a formula is only carried INTO a new row by --inherit's formatting
    copy if it was part of the row above's format; a new row's own formulas have
    to be written afterwards.
    """
    service = _sheets_service(ctx.obj["account"])
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    titles = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta.get("sheets", [])}
    if tab not in titles:
        raise click.ClickException(f"no sheet named {tab!r}; have {', '.join(titles)}")
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "requests": [
                {
                    "insertDimension": {
                        "range": {
                            "sheetId": titles[tab],
                            "dimension": "ROWS",
                            "startIndex": before - 1,
                            "endIndex": before - 1 + count,
                        },
                        "inheritFromBefore": inherit,
                    }
                }
            ]
        },
    ).execute()
    console.print(f"[green]Inserted {count} row(s) above {tab}!{before}[/green]")


@sheets.command("format", epilog="\b\nExamples:\n  gdrive sheets format --spreadsheet-id ID --range 'Sheet1!G2:G50' --wrap --valign TOP\n  gdrive sheets format --spreadsheet-id ID --range 'Sheet1!A2:G50' --row-height 21")
@click.option("--spreadsheet-id", required=True, help="Spreadsheet ID")
@click.option("--range", "cell_range", required=True, help="A1 range notation")
@click.option("--wrap/--no-wrap", default=None, help="Wrap cell text (shows embedded newlines)")
@click.option(
    "--valign",
    type=click.Choice(["TOP", "MIDDLE", "BOTTOM"], case_sensitive=False),
    default=None,
    help="Vertical alignment",
)
@click.option("--autofit-rows", is_flag=True, help="Resize the range's rows to fit their content")
@click.option("--row-height", type=int, default=None, help="Force an exact row height in pixels")
@click.pass_context
def sheets_format(
    ctx,
    spreadsheet_id: str,
    cell_range: str,
    wrap: bool | None,
    valign: str | None,
    autofit_rows: bool,
    row_height: int | None,
) -> None:
    """Format a range: text wrapping, vertical alignment, row heights.

    Wrapping is what makes a newline inside a cell visible, and --autofit-rows
    then grows each row to its content. Run it after the write, since autofit
    measures whatever is in the cells at the time.
    """
    account = ctx.obj["account"]
    service = _sheets_service(account)
    grid = _a1_to_grid_range(service, spreadsheet_id, cell_range)

    requests: list[dict] = []
    cell_format: dict = {}
    if wrap is not None:
        cell_format["wrapStrategy"] = "WRAP" if wrap else "OVERFLOW_CELL"
    if valign:
        cell_format["verticalAlignment"] = valign.upper()
    if cell_format:
        requests.append({
            "repeatCell": {
                "range": grid,
                "cell": {"userEnteredFormat": cell_format},
                "fields": ",".join(f"userEnteredFormat.{k}" for k in cell_format),
            }
        })

    rows = {
        "sheetId": grid["sheetId"],
        "dimension": "ROWS",
        **{k: grid[k] for k in ("startRowIndex", "endRowIndex") if k in grid},
    }
    rows["startIndex"] = rows.pop("startRowIndex", 0)
    if "endRowIndex" in rows:
        rows["endIndex"] = rows.pop("endRowIndex")

    if row_height is not None:
        requests.append({
            "updateDimensionProperties": {
                "range": rows,
                "properties": {"pixelSize": row_height},
                "fields": "pixelSize",
            }
        })
    elif autofit_rows:
        requests.append({"autoResizeDimensions": {"dimensions": rows}})

    if not requests:
        raise click.ClickException("nothing to do: pass --wrap, --valign, --autofit-rows or --row-height")

    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id, body={"requests": requests}
    ).execute()

    # Report the resulting heights: an accepted autoResize request is not proof
    # the rows actually grew, and that is the whole point of calling it.
    meta = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(sheetId,title),data(rowMetadata(pixelSize)))",
        ranges=[cell_range],
    ).execute()
    heights = [
        row.get("pixelSize")
        for sheet in meta.get("sheets", [])
        for block in sheet.get("data", [])
        for row in block.get("rowMetadata", [])
        if row.get("pixelSize")
    ]
    summary = f"[green]Formatted {cell_range} ({len(requests)} request(s))[/green]"
    if heights:
        summary += (
            f" — row heights {min(heights)}-{max(heights)}px"
            f" across {len(heights)} row(s)"
        )
    console.print(summary)


# -- Chat subgroup ----------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive chat spaces --meet\n  gdrive chat read 'Team Weekly' --latest\n  gdrive chat send 'Team Weekly' 'Slides: https://...' --latest --yes")
def chat() -> None:
    """Google Chat spaces and messages, including Google Meet chats."""


@chat.command("spaces", epilog="\b\nExamples:\n  gdrive chat spaces --meet --limit 20\n  gdrive chat spaces --query 'weekly' --since 2026-11-01 --json")
@click.option("--meet", is_flag=True, help="Only the chats Google Meet keeps for calendar meetings.")
@click.option("--query", default=None, help="Keep spaces whose name contains this text (case-insensitive).")
@click.option("--since", default=None, help="Keep spaces active after this date (YYYY-MM-DD or RFC 3339).")
@click.option("--limit", type=click.IntRange(0), default=50, show_default=True, help="Most recently active first; 0 for all.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def chat_spaces(ctx, meet: bool, query: str | None, since: str | None, limit: int, as_json: bool) -> None:
    """List the Chat spaces you belong to, most recently active first.

    A Google Meet chat is a space named "<meeting title> - <date>".
    """
    account = ctx.obj["account"]
    service = _chat_service(account)
    try:
        spaces = _list_spaces(service)
    except HttpError as exc:
        raise click.ClickException(_friendly_http_error(exc, account, "Google Chat API")) from exc
    if meet:
        spaces = [s for s in spaces if _is_meet_space(s)]
    if query:
        spaces = [s for s in spaces if query.casefold() in (s.get("displayName") or "").casefold()]
    if since:
        cutoff = _normalize_modified_after(since)
        spaces = [s for s in spaces if (s.get("lastActiveTime") or "") > cutoff]
    if limit:
        spaces = spaces[:limit]
    rows = [
        {
            "name": s.get("name"),
            "displayName": s.get("displayName"),
            "spaceType": s.get("spaceType"),
            "meet": _is_meet_space(s),
            "lastActiveTime": s.get("lastActiveTime"),
            "members": (s.get("membershipCount") or {}).get("joinedDirectHumanUserCount"),
            "url": s.get("spaceUri"),
        }
        for s in spaces
    ]
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print("[yellow]No matching spaces.[/yellow]")
        return
    table = Table()
    table.add_column("Space", style="dim")
    table.add_column("Name", style="cyan")
    table.add_column("Last active")
    table.add_column("Members", justify="right")
    for r in rows:
        table.add_row(r["name"], r["displayName"] or f"({r['spaceType']})", (r["lastActiveTime"] or "")[:16], str(r["members"] or ""))
    console.print(table)


@chat.command("read", epilog="\b\nExamples:\n  gdrive chat read spaces/AAAAbCdEfGh\n  gdrive chat read 'https://chat.google.com/room/AAAAbCdEfGh'\n  gdrive chat read 'Weekly Sync' --latest --json\n  gdrive chat read 'Planning Review - Nov 24' --since 2026-11-24T10:00:00Z --limit 20")
@click.argument("space")
@click.option("--latest", is_flag=True, help="When several space names match, read the most recently active one.")
@click.option("--since", default=None, help="Only messages after this date (YYYY-MM-DD or RFC 3339).")
@click.option("--limit", type=click.IntRange(0), default=0, show_default=True, help="Keep the newest N messages; 0 for all.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def chat_read(ctx, space: str, latest: bool, since: str | None, limit: int, as_json: bool) -> None:
    """Read the messages of a Chat space, oldest first.

    SPACE is a space ID (spaces/...), a chat.google.com URL, or part of the
    space name, e.g. a meeting title. Names matching several spaces need
    --latest or a longer name.
    """
    account = ctx.obj["account"]
    service = _chat_service(account)
    try:
        found = _resolve_space(service, space, latest)
        messages = [_message_row(m) for m in _list_messages(service, found["name"], since, limit)]
    except HttpError as exc:
        raise click.ClickException(_friendly_http_error(exc, account, "Google Chat API")) from exc
    if as_json:
        click.echo(json.dumps({"space": found.get("name"), "displayName": found.get("displayName"),
                               "url": found.get("spaceUri"), "n": len(messages), "messages": messages}, indent=2))
        return
    console.print(f"[bold]{found.get('displayName') or found.get('name')}[/bold]  [dim]{found.get('name')}[/dim]")
    if not messages:
        console.print("[yellow]No messages.[/yellow]")
        return
    day = None
    for m in messages:
        stamp = m["createTime"] or ""
        if stamp[:10] != day:
            day = stamp[:10]
            console.rule(day)
        files = "".join(
            f"  [dim]\\[{a['name'] or 'file'}{' drive:' + a['driveFileId'] if a['driveFileId'] else ''}][/dim]"
            for a in m["attachments"]
        )
        console.print(f"[dim]{stamp[11:16]}[/dim] [cyan]{m['sender']}[/cyan]: {m['text']}{files}", markup=True, highlight=False)


@chat.command("send", epilog="\b\nExamples:\n  gdrive chat send spaces/AAAAbCdEfGh 'Back in 5'\n  gdrive chat send 'Weekly Sync' 'Notes: https://...' --latest --yes\n  gdrive chat send 'Weekly Sync' --latest --file msg.md --yes --json")
@click.argument("space")
@click.argument("text", required=False)
@click.option("--file", "text_file", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Read the message from this file instead of TEXT.")
@click.option("--latest", is_flag=True, help="When several space names match, post to the most recently active one.")
@click.option("--yes", is_flag=True, help="Post the message; without it, only show what would be posted.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def chat_send(ctx, space: str, text: str | None, text_file: Path | None, latest: bool, yes: bool, as_json: bool) -> None:
    """Post a message as you to a Chat space (dry run unless --yes).

    SPACE is resolved like `chat read`: an ID, a URL or part of the name. A
    Google Meet chat shows the message in the call's chat panel.
    """
    if (text is None) == (text_file is None):
        raise click.UsageError("Give the message as TEXT or --file, not both.")
    body = (text if text is not None else text_file.read_text()).strip()
    if not body:
        raise click.UsageError("The message is empty.")
    account = ctx.obj["account"]
    # A dry run only reads, so it works before the send scope is granted.
    service = _chat_service(account, CHAT_SCOPES + CHAT_SEND_SCOPES if yes else CHAT_SCOPES)
    try:
        found = _resolve_space(service, space, latest)
        if not yes:
            if as_json:
                click.echo(json.dumps({"sent": False, "space": found.get("name"), "displayName": found.get("displayName"), "text": body}, indent=2))
            else:
                click.echo(f"Would post to {found.get('displayName') or found['name']} ({found['name']}):\n{body}\nRe-run with --yes.")
            return
        message = service.spaces().messages().create(parent=found["name"], body={"text": body}).execute()
    except HttpError as exc:
        raise click.ClickException(_friendly_http_error(exc, account, "Google Chat API")) from exc
    row = _message_row(message)
    if as_json:
        click.echo(json.dumps({"sent": True, "space": found.get("name"), "displayName": found.get("displayName"), **row}, indent=2))
        return
    click.echo(f"Posted to {found.get('displayName') or found['name']}: {row['name']}")


# -- Photos subgroup --------------------------------------------------------


def _photos_http(account: str) -> AuthorizedSession:
    """An authorized HTTP session over the Photos token of this account."""
    token = _photos_token_path(account)
    fix = f"Connect Google Photos with: gdrive --account {account} connect --photos"
    if not auth_store.restore(token, "gdrive-photos", account):
        raise click.ClickException(f"Account '{account}' has no Google Photos access.\n  {fix}")
    creds = Credentials.from_authorized_user_file(str(token))
    if not creds.valid:
        try:
            creds.refresh(Request())
        except GoogleAuthError as exc:
            raise click.ClickException(f"The Google Photos sign-in of '{account}' has expired.\n  {fix}") from exc
        auth_store.save(token, json.loads(creds.to_json()), "gdrive-photos", account)
    return AuthorizedSession(creds)


def _photos_fetch(http, ident: str, folder: str, wait_seconds: int, size: int | None, as_json: bool) -> None:
    """Wait for the picking to end, save every item, then drop the session when nothing is missing."""
    if not photos_api.wait(http, ident, wait_seconds):
        raise click.ClickException(
            "The picking is not finished: in Google Photos, choose the photos and press Done.\n"
            f"  Then: gdrive photos download {ident} -o '{folder}' --wait 300"
        )
    rows = photos_api.download(http, photos_api.items(http, ident), Path(folder).expanduser(), size)
    failed = [row for row in rows if row["status"] == "failed"]
    if not failed:
        photos_api.forget(http, ident)
    if as_json:
        click.echo(json.dumps({"session": ident, "n": len(rows), "failed": len(failed), "files": rows}, indent=2))
    else:
        for row in rows:
            click.echo(f"{row['status']}\t{row['path']}" + (f"\t{row['error']}" if row["status"] == "failed" else ""))
    if failed:
        raise click.ClickException(f"{len(failed)} of {len(rows)} not saved. Try again with: gdrive photos download {ident} -o '{folder}'")


@cli.group(epilog="\b\nExamples:\n  gdrive connect --photos\n  gdrive photos pick -o ~/Pictures/trip")
def photos() -> None:
    """Google Photos: the user picks photos in Google's own page, then they are saved here."""


_photos_size = click.option("--size", type=click.IntRange(64, 16383), default=None, help="Longest side in pixels, as JPEG (default: the original file). Videos are not resized.")


@photos.command("pick", epilog="\b\nExamples:\n  gdrive photos pick -o ~/Pictures/trip\n  gdrive photos pick --no-open --json\n  gdrive photos pick -o out --max 30 --size 2048")
@click.option("-o", "--output", "folder", default=None, help="Folder to save into; waits until the user has picked. Without it, only the link and the session id are given.")
@click.option("--max", "limit", type=click.IntRange(1, photos_api.MAX_ITEMS), default=photos_api.MAX_ITEMS, show_default=True, help="Most items the user may pick.")
@click.option("--wait", "wait_seconds", type=click.IntRange(0, 3600), default=600, show_default=True, help="With -o: seconds to wait for the user.")
@_photos_size
@click.option("--no-open", is_flag=True, help="Do not open the link in this computer's browser.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
@click.pass_context
def photos_pick(ctx, folder, limit, wait_seconds, size, no_open, as_json) -> None:
    """Open Google Photos so that the user picks photos (search by name or face works there).

    The link also works on a phone signed in to the same Google account. Only
    the picked items become readable; fetch them with `photos download`.
    """
    try:
        http = _photos_http(ctx.obj["account"])
        picking = photos_api.create(http, limit)
        ident, link = picking["id"], picking["pickerUri"]
        if not no_open:
            webbrowser.open(link)
        if folder:
            click.echo(f"Pick the photos and press Done: {link}", err=True)
            _photos_fetch(http, ident, folder, wait_seconds, size, as_json)
        elif as_json:
            click.echo(json.dumps({"session": ident, "pickerUri": link, "expireTime": picking.get("expireTime")}, indent=2))
        else:
            click.echo(f"{link}\nThen: gdrive photos download {ident} -o FOLDER --wait 300")
    except photos_api.PhotosError as exc:
        raise click.ClickException(str(exc)) from exc


@photos.command("download", epilog="\b\nExamples:\n  gdrive photos download SESSION_ID -o ~/Pictures/trip\n  gdrive photos download SESSION_ID -o out --wait 300 --json")
@click.argument("session_id")
@click.option("-o", "--output", "folder", required=True, help="Folder to save into; files already there are kept.")
@click.option("--wait", "wait_seconds", type=click.IntRange(0, 3600), default=0, show_default=True, help="Seconds to wait for the user to finish picking.")
@_photos_size
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
@click.pass_context
def photos_download(ctx, session_id, folder, wait_seconds, size, as_json) -> None:
    """Save the photos and videos picked in a session (from `photos pick`)."""
    try:
        _photos_fetch(_photos_http(ctx.obj["account"]), session_id, folder, wait_seconds, size, as_json)
    except photos_api.PhotosError as exc:
        raise click.ClickException(str(exc)) from exc


# -- Calendar subgroup ------------------------------------------------------


def _calendar_service(account: str):
    """Build an authenticated Google Calendar API v3 client; tokens connected before Calendar lack its scope."""
    creds = _get_credentials(account)
    granted = set(getattr(creds, "scopes", None) or [])
    if isinstance(creds, Credentials) and not set(cal.CALENDAR_SCOPES) <= granted:
        raise click.ClickException(
            f"Account '{account}' was connected without Google Calendar access.\n"
            f"  Connect it again and tick the Google Calendar box: gdrive --account {account} connect"
        )
    return build("calendar", "v3", credentials=creds)


def _cal_call(request, account: str):
    """Execute with bounded retries on 429/5xx (the client backs off); errors become one-line CLI errors."""
    try:
        return request.execute(num_retries=3)
    except HttpError as exc:
        if exc.resp.status == 404:
            raise click.ClickException(
                "Google Calendar answered 404: no such event or calendar for this account. Check the id, pass "
                "--calendar for an event outside your primary calendar, or try another --account "
                f"({', '.join(_list_accounts())})."
            ) from exc
        raise click.ClickException(_friendly_http_error(exc, account, "Google Calendar API")) from exc


def _calendar_list(service, account: str) -> list[dict]:
    entries, token = [], None
    while True:
        page = _cal_call(service.calendarList().list(pageToken=token, maxResults=250), account)
        entries += page.get("items", [])
        token = page.get("nextPageToken")
        if not token:
            return entries


def _resolve_calendars(entries: list[dict], refs: tuple[str, ...], every: bool) -> list[dict]:
    """Calendar entries from ids, `primary`, or part of a calendar's name; --all keeps those shown in the web UI."""
    if every:
        return [e for e in entries if e.get("selected") or e.get("primary")]
    found = []
    for ref in refs or ("primary",):
        if ref == "primary":
            match = [e for e in entries if e.get("primary")]
        else:
            match = [e for e in entries if e.get("id") == ref] or [
                e for e in entries if ref.casefold() in (e.get("summaryOverride") or e.get("summary") or "").casefold()
            ]
        if not match and "@" in ref:
            # A colleague's address: readable when they share it, without being in the list.
            found.append({"id": ref, "summary": ref})
            continue
        if not match:
            raise click.ClickException(f"No calendar matches '{ref}'. List them with: gdrive calendar calendars")
        if len(match) > 1:
            names = "\n".join(f"  {e['id']}\t{e.get('summary')}" for e in match)
            raise click.ClickException(f"'{ref}' matches several calendars; pass one id:\n{names}")
        found.append(match[0])
    return found


def _cal_zone(tz_name: str | None, entries: list[dict]):
    """--tz, else the primary calendar's zone, else the machine's."""
    name = tz_name or next((e.get("timeZone") for e in entries if e.get("primary")), None)
    if not name:
        return datetime.now().astimezone().tzinfo
    try:
        return cal.zone(name)
    except cal.CalendarError as exc:
        raise click.BadParameter(str(exc), param_hint="--tz") from exc


def _parse(fn, *args, hint: str):
    try:
        return fn(*args)
    except cal.CalendarError as exc:
        raise click.BadParameter(str(exc), param_hint=hint) from exc


def _cal_now() -> datetime:
    return datetime.now(timezone.utc)


def _window(from_: str, to: str, tz, now: datetime) -> tuple[datetime, datetime]:
    """A relative --to (`+5d`) counts from --from, so `--from monday --to +5d` is that work week."""
    start = _parse(cal.parse_when, from_, tz, now, hint="--from")
    end = _parse(cal.parse_when, to, tz, start if to.strip().startswith(("+", "-")) else now, hint="--to")
    if end <= start:
        raise click.BadParameter(f"--to ({cal.rfc3339(end)}) must be after --from ({cal.rfc3339(start)}).", param_hint="--to")
    return start, end


def _list_events(service, account: str, calendar_id: str, time_min: datetime, time_max: datetime,
                 query: str | None, limit: int, max_pages: int = 40) -> list[dict]:
    """Single (expanded) events in the window, start order; fails loudly at the page cap."""
    items, token = [], None
    for _ in range(max_pages):
        page = _cal_call(service.events().list(
            calendarId=calendar_id, timeMin=cal.rfc3339(time_min), timeMax=cal.rfc3339(time_max),
            singleEvents=True, orderBy="startTime", q=query, maxResults=250, pageToken=token,
        ), account)
        items += page.get("items", [])
        token = page.get("nextPageToken")
        if not token or (limit and len(items) >= limit):
            return items
    raise click.ClickException(f"More than {max_pages * 250} events in the window; narrow --from/--to or add --query.")


def _table(headers: list[str], cells: list[list[str]], links: list[str | None] | None = None) -> Table:
    """Columns as wide as their longest cell, so a piped or narrow terminal wraps instead of cutting to `…`."""
    table = Table()
    for i, name in enumerate(headers):
        table.add_column(name, min_width=max([len(name)] + [len(c[i]) for c in cells]))
    for row_index, c in enumerate(cells):
        link = links[row_index] if links else None
        # The title (column 1) links to the event page.
        table.add_row(*[f"[link={link}]{v}[/link]" if link and i == 1 else v for i, v in enumerate(c)])
    return table


def _event_table(rows: list[dict], show_calendar: bool) -> Table:
    headers = ["When", "Title", "Me"] + (["Calendar"] if show_calendar else []) + ["Id"]
    cells = [[cal.when_text(r), r["title"], r["myResponse"] or ""] + ([r["calendar"]] if show_calendar else []) + [r["id"]]
             for r in rows]
    return _table(headers, cells, [r.get("url") for r in rows])


def _event_details(row: dict) -> str:
    out = [cal.line(row, True).split("\t")[0], f"  id: {row['id']}", f"  calendar: {row['calendar']}"]
    for key in ("status", "myResponse", "organizer", "location", "meet", "url", "recurringEventId"):
        if row.get(key):
            out.append(f"  {key}: {row[key]}")
    if row.get("recurrence"):
        out.append(f"  recurrence: {'; '.join(row['recurrence'])}")
    for a in row["attendees"]:
        tags = ", ".join(t for t in (a["response"], "optional" if a["optional"] else "", "organizer" if a["organizer"] else "") if t)
        out.append(f"  attendee: {a['email']}" + (f" ({a['name']})" if a["name"] else "") + f" [{tags}]")
    for f in row["attachments"]:
        out.append(f"  attachment: {f['title']} {f['url']}")
    if row.get("description"):
        out.append("  description:\n    " + row["description"].strip().replace("\n", "\n    "))
    return "\n".join(out)


def _send_updates(notify: bool) -> str:
    return "all" if notify else "none"


def _request_id() -> str:
    """Idempotency key Google requires for a new Meet conference."""
    return f"gdrive-{time.time_ns()}"


@cli.group(epilog="\b\nExamples:\n  gdrive calendar events\n  gdrive calendar events --from tomorrow --to +1d --all\n  gdrive calendar free --who someone@example.com --duration 30m\n  gdrive calendar create --title 'Sync' --start 'tomorrow 14:00' --duration 30m --attendee someone@example.com --meet --yes")
def calendar() -> None:
    """Google Calendar: agenda, event details, free slots, create, update, delete, answer invitations."""


@calendar.command("calendars", epilog="\b\nExamples:\n  gdrive calendar calendars\n  gdrive --account work calendar calendars --json")
@click.option("--limit", type=click.IntRange(0), default=0, show_default=True, help="Keep the first N; 0 for all.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--pretty", is_flag=True, help="A rich table for a human at a terminal.")
@click.pass_context
def calendar_calendars(ctx, limit: int, as_json: bool, pretty: bool) -> None:
    """List the calendars this account sees: primary first, then by name."""
    account = ctx.obj["account"]
    entries = _calendar_list(_calendar_service(account), account)
    rows = sorted(
        ({"id": e["id"], "name": e.get("summaryOverride") or e.get("summary"), "primary": bool(e.get("primary")),
          "access": e.get("accessRole"), "timeZone": e.get("timeZone"), "shown": bool(e.get("selected"))} for e in entries),
        key=lambda r: (not r["primary"], (r["name"] or "").casefold(), r["id"]),
    )
    rows = rows[:limit] if limit else rows
    if as_json:
        click.echo(json.dumps(rows, indent=2))
    elif pretty:
        cells = [[("* " if r["primary"] else "") + (r["name"] or ""), r["access"] or "", r["timeZone"] or "", r["id"]] for r in rows]
        console.print(_table(["Name", "Access", "Time zone", "Id"], cells), crop=False)
    else:
        for r in rows:
            click.echo(f"{r['name']}{' (primary)' if r['primary'] else ''}  {r['access']}  {r['timeZone']}\t{r['id']}")


@calendar.command("events", epilog="\b\nExamples:\n  gdrive calendar events\n  gdrive calendar events --from today --to +1d\n  gdrive calendar events --from monday --to +5d --all --pretty\n  gdrive calendar events -c Team -q standup --json\n  gdrive calendar events -c someone@example.com --from 2026-12-14 --to 2026-12-15")
@click.option("-c", "--calendar", "calendars", multiple=True, help="Calendar id, `primary`, part of its name, or a colleague's email; repeatable (default: primary).")
@click.option("--all", "every", is_flag=True, help="Every calendar shown in the Google Calendar web UI.")
@click.option("--from", "from_", default="today", show_default=True, help="Window start: today, tomorrow, monday, YYYY-MM-DD, 'YYYY-MM-DD HH:MM', RFC 3339, now, +2d.")
@click.option("--to", default="+7d", show_default=True, help="Window end, same forms; a relative one counts from --from.")
@click.option("-q", "--query", default=None, help="Free text Google matches against title, description, location and attendees.")
@click.option("--hide-declined", is_flag=True, help="Drop events you declined.")
@click.option("--tz", "tz_name", default=None, help="Zone for naive times (default: the primary calendar's).")
@click.option("--limit", type=click.IntRange(0), default=100, show_default=True, help="Keep the first N events; 0 for all.")
@click.option("--json", "as_json", is_flag=True, help="Emit normalized JSON")
@click.option("--raw", is_flag=True, help="Emit the API's event documents untouched.")
@click.option("--pretty", is_flag=True, help="A rich table for a human at a terminal.")
@click.pass_context
def calendar_events(ctx, calendars, every, from_, to, query, hide_declined, tz_name, limit, as_json, raw, pretty) -> None:
    """List events in a window, chronologically, recurring events expanded.

    One line per event: when (with the calendar's UTC offset), title, your
    answer when not accepted, then the event id (and the calendar id when
    several calendars are listed), tab-separated.
    """
    account = ctx.obj["account"]
    service = _calendar_service(account)
    entries = _calendar_list(service, account)
    targets = _resolve_calendars(entries, calendars, every)
    start, end = _window(from_, to, _cal_zone(tz_name, entries), _cal_now())
    pairs = []
    for entry in targets:
        pairs += [(cal.event_row(e, entry["id"]), e) for e in _list_events(service, account, entry["id"], start, end, query, limit)]
    pairs.sort(key=lambda p: cal.sort_key(p[0]))
    if hide_declined:
        pairs = [p for p in pairs if p[0]["myResponse"] != "declined"]
    pairs = pairs[:limit] if limit else pairs
    if raw:
        click.echo(json.dumps([p[1] for p in pairs], indent=2))
        return
    rows = [p[0] for p in pairs]
    if as_json:
        click.echo(json.dumps({"from": cal.rfc3339(start), "to": cal.rfc3339(end), "calendars": [t["id"] for t in targets],
                               "n": len(rows), "events": rows}, indent=2))
    elif pretty:
        console.print(_event_table(rows, len(targets) > 1), crop=False)
    else:
        if not rows:
            logger.warning("No events between %s and %s.", cal.rfc3339(start), cal.rfc3339(end))
        for r in rows:
            click.echo(cal.line(r, len(targets) > 1))


# `agenda` is the name agents guess for `events`; hidden so help and tool lists show one command.
calendar_agenda = copy.copy(calendar_events)
calendar_agenda.hidden = True
calendar.add_command(calendar_agenda, "agenda")


@calendar.command("event", epilog="\b\nExamples:\n  gdrive calendar event EVENT_ID\n  gdrive calendar event EVENT_ID OTHER_ID --json\n  gdrive calendar event 'https://www.google.com/calendar/event?eid=...'\n  gdrive calendar event EVENT_ID -c Team --raw")
@click.argument("refs", nargs=-1, required=True)
@click.option("-c", "--calendar", "calendar_ref", default="primary", show_default=True, help="Calendar holding the events (id or part of its name).")
@click.option("--json", "as_json", is_flag=True, help="Emit normalized JSON (a list)")
@click.option("--raw", is_flag=True, help="Emit the API's event documents untouched.")
@click.option("--pretty", is_flag=True, help="A rich table, then the details, for a human at a terminal.")
@click.pass_context
def calendar_event(ctx, refs, calendar_ref, as_json, raw, pretty) -> None:
    """Show events in full: attendees and their answers, Meet link, description, attachments.

    REFS are event ids (as `events` prints them) or Google Calendar event links; several at once.
    """
    account = ctx.obj["account"]
    service = _calendar_service(account)
    default_calendar = _resolve_calendars(_calendar_list(service, account), (calendar_ref,), False)[0]["id"]
    rows, raws = [], []
    for ref in refs:
        event_id, from_link = _parse(cal.event_ref, ref, hint="REFS")
        calendar_id = from_link or default_calendar
        event = _cal_call(service.events().get(calendarId=calendar_id, eventId=event_id), account)
        raws.append(event)
        rows.append(cal.event_row(event, calendar_id))
    if raw:
        click.echo(json.dumps(raws, indent=2))
    elif as_json:
        click.echo(json.dumps(rows, indent=2))
    elif pretty:
        console.print(_event_table(rows, True), crop=False)
        for r in rows:
            console.print(_event_details(r), markup=False, highlight=False)
    else:
        click.echo("\n\n".join(_event_details(r) for r in rows))


def _write_target(ctx, calendar_ref: str, tz_name: str | None):
    """(account, service, calendar id, zone) for a write; naive times read in that calendar's zone."""
    account = ctx.obj["account"]
    service = _calendar_service(account)
    entries = _calendar_list(service, account)
    entry = _resolve_calendars(entries, (calendar_ref,), False)[0]
    return account, service, entry["id"], _cal_zone(tz_name or entry.get("timeZone"), entries)


def _times(start_text: str, end_text: str | None, duration: str | None, all_day: bool, tz, now: datetime,
           default: timedelta | None):
    """(start, end) from the flags; all-day takes days, --end being the last day (inclusive)."""
    if all_day:
        start = _parse(cal.parse_date, start_text, tz, now, hint="--start")
        last = _parse(cal.parse_date, end_text, tz, now, hint="--end") if end_text else start
        if last < start:
            raise click.BadParameter("--end is before --start.", param_hint="--end")
        return start, last + timedelta(days=1)
    start = _parse(cal.parse_when, start_text, tz, now, hint="--start")
    if end_text:
        end = _parse(cal.parse_when, end_text, tz, start if end_text.strip().startswith(("+", "-")) else now, hint="--end")
    else:
        end = start + (_parse(cal.parse_duration, duration, hint="--duration") if duration else default)
    if end <= start:
        raise click.BadParameter("The event must end after it starts.", param_hint="--end")
    return start, end


def _dry_run(as_json: bool, action: str, calendar_id: str, request: dict) -> None:
    if as_json:
        click.echo(json.dumps({"done": False, "action": action, "calendar": calendar_id, "request": request}, indent=2))
    else:
        click.echo(f"Would {action} on {calendar_id}:\n{json.dumps(request, indent=2)}\nRe-run with --yes.")


def _done(as_json: bool, action: str, calendar_id: str, row: dict) -> None:
    if as_json:
        click.echo(json.dumps({"done": True, "action": action, "calendar": calendar_id, "event": row}, indent=2))
        return
    click.echo("\n".join([f"{action.capitalize()}: {cal.line(row, True)}"] + [v for v in (row.get("meet"), row.get("url")) if v]))


@calendar.command("create", epilog="\b\nExamples:\n  gdrive calendar create --title Sync --start 'tomorrow 14:00' --duration 30m\n  gdrive calendar create --title '1:1' --start '2026-12-15 10:00' --end '2026-12-15 10:45' --attendee someone@example.com --meet --yes\n  gdrive calendar create --title Off --start 2026-12-24 --end 2026-12-26 --all-day --yes --json\n  gdrive calendar create --title Weekly --start 'monday 09:30' --duration 15m --repeat 'RRULE:FREQ=WEEKLY;COUNT=10' --yes")
@click.option("--title", required=True, help="Event title.")
@click.option("--start", "start_text", required=True, help="Start: 'YYYY-MM-DD HH:MM', 'tomorrow 14:00', RFC 3339; a day with --all-day.")
@click.option("--end", "end_text", default=None, help="End, same forms; with --all-day the last day (inclusive).")
@click.option("--duration", default=None, help="Instead of --end: 30m, 1h, 1h30m (default 30m).")
@click.option("--all-day", is_flag=True, help="An all-day event: --start/--end are days.")
@click.option("--attendee", "attendees", multiple=True, help="Guest email; repeatable.")
@click.option("--description", default=None, help="Event description.")
@click.option("--description-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Read the description from this file.")
@click.option("--location", default=None, help="Location text.")
@click.option("--meet", is_flag=True, help="Add a Google Meet link.")
@click.option("--repeat", "recurrence", multiple=True, help="RFC 5545 line, e.g. 'RRULE:FREQ=WEEKLY;COUNT=10'; repeatable.")
@click.option("-c", "--calendar", "calendar_ref", default="primary", show_default=True, help="Calendar to create it in.")
@click.option("--tz", "tz_name", default=None, help="Zone for naive times (default: the calendar's).")
@click.option("--notify/--no-notify", default=True, show_default=True, help="Email the guests.")
@click.option("--yes", is_flag=True, help="Create it; without it, only show the request.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def calendar_create(ctx, title, start_text, end_text, duration, all_day, attendees, description, description_file,
                    location, meet, recurrence, calendar_ref, tz_name, notify, yes, as_json) -> None:
    """Create an event (dry run unless --yes)."""
    if end_text and duration:
        raise click.UsageError("Give --end or --duration, not both.")
    if description_file:
        description = description_file.read_text()
    account, service, calendar_id, tz = _write_target(ctx, calendar_ref, tz_name)
    start, end = _times(start_text, end_text, duration, all_day, tz, _cal_now(), timedelta(minutes=30))
    body = cal.build_event(title=title, start=start, end=end, tz_name=getattr(tz, "key", None), attendees=list(attendees),
                           description=description, location=location, meet=meet, request_id=_request_id(),
                           recurrence=list(recurrence))
    if not yes:
        _dry_run(as_json, "create", calendar_id, body)
        return
    event = _cal_call(service.events().insert(calendarId=calendar_id, body=body, conferenceDataVersion=1 if meet else 0,
                                              sendUpdates=_send_updates(notify)), account)
    _done(as_json, "created", calendar_id, cal.event_row(event, calendar_id))


@calendar.command("update", epilog="\b\nExamples:\n  gdrive calendar update EVENT_ID --start 'tomorrow 15:00'\n  gdrive calendar update EVENT_ID --title 'Sync (moved)' --start '2026-12-15 16:00' --duration 45m --yes\n  gdrive calendar update EVENT_ID --add-attendee someone@example.com --meet --yes --json")
@click.argument("ref")
@click.option("--title", default=None, help="New title.")
@click.option("--start", "start_text", default=None, help="New start; without --end/--duration the event keeps its length.")
@click.option("--end", "end_text", default=None, help="New end.")
@click.option("--duration", default=None, help="New length from the (new) start: 30m, 1h.")
@click.option("--all-day", is_flag=True, help="--start/--end are days (inclusive last day).")
@click.option("--description", default=None, help="Replace the description.")
@click.option("--location", default=None, help="Replace the location.")
@click.option("--add-attendee", "add", multiple=True, help="Invite this email; repeatable.")
@click.option("--remove-attendee", "remove", multiple=True, help="Uninvite this email; repeatable.")
@click.option("--meet", is_flag=True, help="Add a Google Meet link.")
@click.option("-c", "--calendar", "calendar_ref", default="primary", show_default=True, help="Calendar holding the event.")
@click.option("--tz", "tz_name", default=None, help="Zone for naive times (default: the calendar's).")
@click.option("--notify/--no-notify", default=True, show_default=True, help="Email the guests about the change.")
@click.option("--yes", is_flag=True, help="Apply it; without it, only show the change.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def calendar_update(ctx, ref, title, start_text, end_text, duration, all_day, description, location, add, remove, meet,
                    calendar_ref, tz_name, notify, yes, as_json) -> None:
    """Change only the fields given on an event (dry run unless --yes).

    REF is an event id or link. A recurring event's instance id changes that
    occurrence; its series id (recurringEventId) changes every occurrence.
    """
    if end_text and duration:
        raise click.UsageError("Give --end or --duration, not both.")
    account, service, calendar_id, tz = _write_target(ctx, calendar_ref, tz_name)
    event_id, from_link = _parse(cal.event_ref, ref, hint="REF")
    calendar_id = from_link or calendar_id
    current = _cal_call(service.events().get(calendarId=calendar_id, eventId=event_id), account)
    old = cal.event_row(current, calendar_id)
    start = end = None
    if start_text or end_text or duration:
        if old["allDay"] or all_day:
            start, end = _times(start_text or old["start"], end_text, duration, True, tz, _cal_now(), None)
        else:
            old_start = datetime.fromisoformat(old["start"].replace("Z", "+00:00"))
            length = datetime.fromisoformat(old["end"].replace("Z", "+00:00")) - old_start
            start, end = _times(start_text or old["start"], end_text, duration, False, tz, _cal_now(), length)
    body = cal.build_event(title=title, start=start, end=end, tz_name=getattr(tz, "key", None) if start else None,
                           description=description, location=location, meet=meet, request_id=_request_id())
    if add or remove:
        body["attendees"] = _parse(cal.merge_attendees, current.get("attendees", []), list(add), list(remove), hint="--remove-attendee")
    if not body:
        raise click.UsageError("Nothing to change: pass --title, --start, --end, --duration, --description, --location, "
                               "--add-attendee, --remove-attendee or --meet.")
    if not yes:
        _dry_run(as_json, f"update '{old['title']}' ({event_id})", calendar_id, body)
        return
    event = _cal_call(service.events().patch(calendarId=calendar_id, eventId=event_id, body=body,
                                             conferenceDataVersion=1 if meet else 0, sendUpdates=_send_updates(notify)), account)
    _done(as_json, "updated", calendar_id, cal.event_row(event, calendar_id))


@calendar.command("delete", epilog="\b\nExamples:\n  gdrive calendar delete EVENT_ID\n  gdrive calendar delete EVENT_ID OTHER_ID --yes --json\n  gdrive calendar delete EVENT_ID --no-notify --yes")
@click.argument("refs", nargs=-1, required=True)
@click.option("-c", "--calendar", "calendar_ref", default="primary", show_default=True, help="Calendar holding the events.")
@click.option("--notify/--no-notify", default=True, show_default=True, help="Email the guests a cancellation.")
@click.option("--yes", is_flag=True, help="Delete; without it, only list what would go.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def calendar_delete(ctx, refs, calendar_ref, notify, yes, as_json) -> None:
    """Delete events (dry run unless --yes); an already deleted one is reported, not an error."""
    account, service, default_calendar, _ = _write_target(ctx, calendar_ref, None)
    results = []
    for ref in refs:
        event_id, from_link = _parse(cal.event_ref, ref, hint="REFS")
        calendar_id = from_link or default_calendar
        row = cal.event_row(_cal_call(service.events().get(calendarId=calendar_id, eventId=event_id), account), calendar_id)
        if row["status"] == "cancelled":
            result = "already deleted"
        elif yes:
            _cal_call(service.events().delete(calendarId=calendar_id, eventId=event_id, sendUpdates=_send_updates(notify)), account)
            result = "deleted"
        else:
            result = "would delete"
        results.append({"id": event_id, "calendar": calendar_id, "title": row["title"], "start": row["start"], "result": result})
    if as_json:
        click.echo(json.dumps(results, indent=2))
        return
    for r in results:
        click.echo(f"{r['result']}: {r['start']} {r['title']}\t{r['id']}")
    if not yes:
        click.echo("Re-run with --yes.")


@calendar.command("respond", epilog="\b\nExamples:\n  gdrive calendar respond EVENT_ID accept\n  gdrive calendar respond EVENT_ID decline --yes\n  gdrive calendar respond EVENT_ID OTHER_ID tentative --no-notify --yes --json")
@click.argument("args", nargs=-1, required=True, metavar="REF... ANSWER")
@click.option("-c", "--calendar", "calendar_ref", default="primary", show_default=True, help="Calendar holding the events.")
@click.option("--notify/--no-notify", default=True, show_default=True, help="Email the organizer your answer.")
@click.option("--yes", is_flag=True, help="Send the answer; without it, only show it.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def calendar_respond(ctx, args, calendar_ref, notify, yes, as_json) -> None:
    """Answer invitations with accept, decline or tentative (dry run unless --yes)."""
    *refs, answer = args
    response = cal.RESPONSES.get(answer.lower())
    if not refs or not response:
        raise click.UsageError("Usage: gdrive calendar respond EVENT_ID [EVENT_ID...] accept|decline|tentative [--yes]")
    account, service, default_calendar, _ = _write_target(ctx, calendar_ref, None)
    results = []
    for ref in refs:
        event_id, from_link = _parse(cal.event_ref, ref, hint="REF")
        calendar_id = from_link or default_calendar
        event = _cal_call(service.events().get(calendarId=calendar_id, eventId=event_id), account)
        attendees = _parse(cal.set_my_response, event.get("attendees", []), response, hint="REF")
        before = cal.event_row(event, calendar_id)["myResponse"]
        if before == response:
            result = f"already {response}"
        elif yes:
            _cal_call(service.events().patch(calendarId=calendar_id, eventId=event_id, body={"attendees": attendees},
                                             sendUpdates=_send_updates(notify)), account)
            result = response
        else:
            result = f"would answer {response}"
        row = cal.event_row(event, calendar_id)
        results.append({"id": event_id, "calendar": calendar_id, "title": row["title"], "start": row["start"], "result": result})
    if as_json:
        click.echo(json.dumps(results, indent=2))
        return
    for r in results:
        click.echo(f"{r['result']}: {r['start']} {r['title']}\t{r['id']}")
    if not yes:
        click.echo("Re-run with --yes.")


@calendar.command("free", epilog="\b\nExamples:\n  gdrive calendar free\n  gdrive calendar free --who someone@example.com --who other@example.com --duration 45m --from tomorrow --to +3d\n  gdrive calendar free --day-start 08:30 --day-end 19:00 --json\n  gdrive calendar free --busy --who someone@example.com")
@click.option("--who", multiple=True, help="Email (or calendar id) whose busy time counts; repeatable. You are always included.")
@click.option("--from", "from_", default="now", show_default=True, help="Window start (same forms as `events`).")
@click.option("--to", default="+5d", show_default=True, help="Window end; a relative one counts from --from.")
@click.option("--duration", default="30m", show_default=True, help="Shortest slot worth listing.")
@click.option("--day-start", default="09:00", show_default=True, help="Working day start, in --tz.")
@click.option("--day-end", default="18:00", show_default=True, help="Working day end, in --tz.")
@click.option("--weekends", is_flag=True, help="Also look on Saturday and Sunday.")
@click.option("--busy", "show_busy", is_flag=True, help="Print each person's busy intervals instead of the free slots.")
@click.option("--tz", "tz_name", default=None, help="Zone of the working hours (default: the primary calendar's).")
@click.option("--limit", type=click.IntRange(0), default=20, show_default=True, help="Keep the first N rows; 0 for all.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--pretty", is_flag=True, help="A rich table for a human at a terminal.")
@click.pass_context
def calendar_free(ctx, who, from_, to, duration, day_start, day_end, weekends, show_busy, tz_name, limit, as_json, pretty) -> None:
    """Find common free slots in working hours from Google's free/busy for you and --who.

    Fails when a --who calendar is unreadable (outside your organization and
    not shared with you): its time would otherwise look free.
    """
    account = ctx.obj["account"]
    service = _calendar_service(account)
    tz = _cal_zone(tz_name, _calendar_list(service, account))
    start, end = _window(from_, to, tz, _cal_now())
    minimum = _parse(cal.parse_duration, duration, hint="--duration")
    try:
        hours = (time_cls.fromisoformat(day_start.zfill(5)), time_cls.fromisoformat(day_end.zfill(5)))
    except ValueError as exc:
        raise click.BadParameter("Use HH:MM, e.g. --day-start 09:00 --day-end 18:00.") from exc
    ids = ["primary"] + [w for w in who if w != "primary"]
    answer = _cal_call(service.freebusy().query(body={
        "timeMin": cal.rfc3339(start), "timeMax": cal.rfc3339(end), "items": [{"id": i} for i in ids],
    }), account)
    calendars = answer.get("calendars", {})
    errors = {i: [e.get("reason") for e in c["errors"]] for i, c in calendars.items() if c.get("errors")}
    if errors:
        detail = "; ".join(f"{i}: {', '.join(r)}" for i, r in sorted(errors.items()))
        raise click.ClickException(f"Cannot read the free/busy of {detail}. Drop that --who or ask them to share their calendar.")
    busy = {i: [(cal.instant(b["start"]), cal.instant(b["end"])) for b in c.get("busy", [])] for i, c in calendars.items()}
    if show_busy:
        rows = [{"who": i, "start": cal.rfc3339(s.astimezone(tz)), "end": cal.rfc3339(e.astimezone(tz))}
                for i in sorted(busy) for s, e in busy[i]]
    else:
        slots = cal.free_slots([b for spans in busy.values() for b in spans], start, end, tz, *hours, minimum, weekends)
        rows = [{"start": cal.rfc3339(s.astimezone(tz)), "end": cal.rfc3339(e.astimezone(tz)),
                 "minutes": int((e - s).total_seconds() // 60)} for s, e in slots]
    rows = rows[:limit] if limit else rows
    if as_json:
        click.echo(json.dumps({"from": cal.rfc3339(start), "to": cal.rfc3339(end), "who": sorted(busy),
                               "busy" if show_busy else "free": rows}, indent=2))
    elif pretty:
        keys = ["who", "start", "end"] if show_busy else ["start", "end", "minutes"]
        console.print(_table(keys, [[str(r[k]) for k in keys] for r in rows]), crop=False)
    else:
        if not rows:
            logger.warning("No %s in the window.", "busy time" if show_busy else f"free slot of {duration}")
        for r in rows:
            click.echo(f"{r['start']} -> {r['end']}\t{r['who']}" if show_busy else f"{r['start']} -> {r['end']}  ({r['minutes']} min)")


# -- Pipeline subgroup ------------------------------------------------------


@cli.group(epilog="\b\nExamples:\n  gdrive pipeline pdf-to-table --file-id FILE_ID")
def pipeline() -> None:
    """Compound operations: PDF extraction -> Sheets."""


@pipeline.command("pdf-to-table", epilog="\b\nExamples:\n  gdrive pipeline pdf-to-table --file-id FILE_ID")
@click.option("--file-id", required=True, help="Drive PDF file ID")
@click.pass_context
def pipeline_pdf_to_table(ctx, file_id: str) -> None:
    """Extract text from a PDF and display as structured output.

    Outputs the raw extracted text — Claude can then parse this
    and decide what to write to Sheets.
    """
    account = ctx.obj["account"]
    text = _download_and_extract_pdf(file_id, account)
    console.print(text)


@pipeline.command("folder-summary", epilog="\b\nExamples:\n  gdrive pipeline folder-summary --folder-id FOLDER_ID")
@click.option("--folder-id", required=True, help="Drive folder ID")
@click.pass_context
def pipeline_folder_summary(ctx, folder_id: str) -> None:
    """Extract text from all PDFs in a folder and display summaries."""
    account = ctx.obj["account"]
    files = _list_files(folder_id, account, mime_type="application/pdf")

    if not files:
        console.print("[yellow]No PDFs found.[/yellow]")
        return

    # Summary table first
    table = Table(title="PDFs Found")
    table.add_column("#", style="dim")
    table.add_column("Name", style="cyan")
    table.add_column("ID", style="dim")

    for i, f in enumerate(files, start=1):
        table.add_row(str(i), f["name"], f["id"])

    console.print(table)
    console.print()

    # Then extract each
    for f in files:
        console.rule(f"[bold]{f['name']}[/bold]")
        try:
            text = _download_and_extract_pdf(f["id"], account)
            # Show first 2000 chars as preview
            preview = text[:2000]
            if len(text) > 2000:
                preview += f"\n\n[dim]... ({len(text) - 2000} more characters)[/dim]"
            console.print(preview)
        except Exception as exc:
            console.print(f"[red]Error: {exc}[/red]")
        console.print()


if __name__ == "__main__":
    try:
        cli()
    except HttpError as exc:
        click.echo(f"Error: {_friendly_http_error(exc)}", err=True)
        raise SystemExit(1) from exc
