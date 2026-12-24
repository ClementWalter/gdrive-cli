"""Google Photos through the Picker API: the user picks in Google Photos, this module fetches what was picked.

Google offers no way to list or search a whole library: an app sees only the
items of a picking session. Photos keep their EXIF, except the place, which
Google strips.
"""

import hashlib
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

API = "https://photospicker.googleapis.com/v1"
PHOTOS_SCOPES = ["https://www.googleapis.com/auth/photospicker.mediaitems.readonly"]
MAX_ITEMS = 2000
WORKERS = 6
RETRIES = 3
TIMEOUT = 120


class PhotosError(RuntimeError):
    """A picker problem whose message names the next step."""


def seconds(duration: str | None, default: float) -> float:
    """A protobuf duration such as `5s` or `3.5s`."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s", duration or "")
    return float(match[1]) if match else default


def send(http, method: str, url: str, **kwargs):
    """One request, tried again on 429 and 5xx; other failures become a one-line error."""
    for attempt in range(RETRIES + 1):
        answer = http.request(method, url, timeout=TIMEOUT, **kwargs)
        if answer.status_code != 429 and answer.status_code < 500:
            break
        if attempt < RETRIES:
            time.sleep(2 ** attempt)
    if answer.status_code >= 400:
        raise PhotosError(explain(answer))
    return answer


def explain(answer) -> str:
    try:
        error = answer.json().get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    message = error.get("message") or f"HTTP {answer.status_code}"
    if "has not been used" in message or "is disabled" in message:
        return ("The Google Photos Picker API is off in the OAuth client's project. Enable it at "
                "https://console.cloud.google.com/apis/library/photospicker.googleapis.com , then try again.")
    if error.get("status") == "FAILED_PRECONDITION":
        return "Nothing is picked yet in this session: open its link, choose the photos and press Done."
    if answer.status_code == 404:
        return "No such picking session, or it has expired. Start another one with: gdrive photos pick"
    return f"Google Photos error: {message}"


def create(http, limit: int) -> dict:
    return send(http, "POST", f"{API}/sessions", json={"pickingConfig": {"maxItemCount": str(limit)}}).json()


def session(http, ident: str) -> dict:
    return send(http, "GET", f"{API}/sessions/{ident}").json()


def forget(http, ident: str) -> None:
    send(http, "DELETE", f"{API}/sessions/{ident}")


def wait(http, ident: str, limit: float) -> bool:
    """Whether the user has finished picking, asking at Google's pace for at most `limit` seconds."""
    deadline = time.monotonic() + limit
    while True:
        state = session(http, ident)
        if state.get("mediaItemsSet"):
            return True
        pause = seconds((state.get("pollingConfig") or {}).get("pollInterval"), 5)
        if time.monotonic() + pause > deadline:
            return False
        time.sleep(pause)


def items(http, ident: str) -> list[dict]:
    """Every picked item, across pages."""
    found, token = [], None
    while True:
        params = {"sessionId": ident, "pageSize": 100, **({"pageToken": token} if token else {})}
        page = send(http, "GET", f"{API}/mediaItems", params=params).json()
        found += page.get("mediaItems", [])
        token = page.get("nextPageToken")
        if not token:
            return found


def file_name(item: dict, size: int | None = None) -> str:
    """The original name plus a mark of the item's id: phones reuse names such as IMG_0001."""
    name = Path((item.get("mediaFile") or {}).get("filename") or "photo").name
    stem, suffix = os.path.splitext(re.sub(r"[^\w.\- ()]", "_", name).lstrip(".") or "photo")
    # A resized photo is always delivered as JPEG.
    suffix = ".jpg" if size and item.get("type") != "VIDEO" else suffix
    return f"{stem}_{hashlib.sha256(item['id'].encode()).hexdigest()[:8]}{suffix}"


def source(item: dict, size: int | None = None) -> str:
    """The address of an item's bytes; the token may only travel to Google's own hosts."""
    base = item["mediaFile"]["baseUrl"]
    host = urlparse(base)
    if host.scheme != "https" or not (host.hostname or "").endswith(".googleusercontent.com"):
        raise PhotosError(f"Unexpected download host: {host.hostname}")
    if item.get("type") == "VIDEO":
        return base + "=dv"
    return base + (f"=w{size}-h{size}" if size else "=d")


def fetch(http, item: dict, folder: Path, size: int | None = None) -> dict:
    """Download one item unless it is there already; a cut download leaves no half file behind."""
    media = item["mediaFile"]
    meta = media.get("mediaFileMetadata") or {}
    path = folder / file_name(item, size)
    row = {"path": str(path), "filename": media.get("filename"), "type": item.get("type"), "mimeType": media.get("mimeType"),
           "createTime": item.get("createTime"), "width": meta.get("width"), "height": meta.get("height"), "status": "kept"}
    if path.exists():
        return row
    part = path.with_name(path.name + ".part")
    try:
        with send(http, "GET", source(item, size), stream=True) as answer, open(part, "wb") as out:
            for chunk in answer.iter_content(1 << 20):
                out.write(chunk)
        os.replace(part, path)
    except (OSError, PhotosError) as exc:
        return {**row, "status": "failed", "error": str(exc)}
    finally:
        part.unlink(missing_ok=True)
    return {**row, "status": "saved"}


def download(http, picked: list[dict], folder: Path, size: int | None = None) -> list[dict]:
    """Fetch the picked items into `folder`, a few at a time, in the order picked."""
    folder.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(lambda item: fetch(http, item, folder, size), picked))
