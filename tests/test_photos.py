#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pytest==9.1.1",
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
"""Terminal-free setup: client sources, the setup guide, and the loopback consent against a stub token endpoint."""
"""Google Photos: picking sessions and downloads against a stub HTTP session. No network, no real token."""

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gdrive_cli as cli
import gdrive_photos as photos

HOST = "https://lh3.googleusercontent.com/ppa/"


def item(ident, filename="IMG_0001.HEIC", kind="PHOTO", host=HOST):
    return {"id": ident, "type": kind, "createTime": "2026-07-01T10:00:00Z",
            "mediaFile": {"baseUrl": host + ident, "filename": filename, "mimeType": "image/heif",
                          "mediaFileMetadata": {"width": 4032, "height": 3024}}}


class Answer:
    def __init__(self, status=200, body=None, chunks=(b"pixels",)):
        self.status_code, self._body, self._chunks = status, body, chunks

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body

    def iter_content(self, _size):
        yield from self._chunks

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class StubPhotos:
    """The picker endpoints over in-memory items, two to a page; `ready_after` polls until the user is done."""

    def __init__(self, picked=(), ready_after=0, broken=()):
        self.picked, self.polls_left, self.broken, self.calls = list(picked), ready_after, set(broken), []

    def request(self, method, url, params=None, **kwargs):
        self.calls.append((method, url, kwargs.get("json")))
        if url.startswith(HOST):
            return Answer(403, {"error": {"message": "gone"}}) if url.split("/")[-1].split("=")[0] in self.broken else Answer()
        if method == "POST":
            return Answer(body={"id": "s1", "pickerUri": "https://photos.google.com/picker/s1"})
        if method == "DELETE":
            return Answer(body={})
        if url.endswith("/mediaItems"):
            start = int(params.get("pageToken") or 0)
            more = {"nextPageToken": str(start + 2)} if start + 2 < len(self.picked) else {}
            return Answer(body={"mediaItems": self.picked[start:start + 2], **more})
        self.polls_left -= 1
        return Answer(body={"id": "s1", "mediaItemsSet": self.polls_left < 0, "pollingConfig": {"pollInterval": "5s"}})

    def urls(self):
        return [url for _, url, _ in self.calls]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(photos.time, "sleep", lambda _s: None)


@pytest.fixture
def run(monkeypatch):
    """Run the CLI over a stub, with the browser recorded instead of opened."""
    def call(stub, *args):
        monkeypatch.setattr(cli, "_photos_http", lambda _account: stub)
        monkeypatch.setattr(cli.webbrowser, "open", lambda url: stub.calls.append(("OPEN", url, None)))
        return CliRunner().invoke(cli.cli, ["photos", *args])
    return call


@pytest.mark.parametrize(("text", "expected"), [("5s", 5), ("3.5s", 3.5), (None, 7), ("soon", 7)])
def test_poll_interval_is_read_from_a_duration(text, expected):
    assert photos.seconds(text, 7) == expected


def test_items_are_read_across_pages():
    assert [i["id"] for i in photos.items(StubPhotos([item("a"), item("b"), item("c")]), "s1")] == ["a", "b", "c"]


def test_two_photos_of_one_name_get_two_files():
    assert photos.file_name(item("a")) != photos.file_name(item("b"))


def test_a_photo_keeps_its_name_between_sessions():
    assert photos.file_name(item("a")) == photos.file_name(item("a"))


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b.jpg", ".hidden.jpg", "x\\y.jpg"])
def test_a_file_name_never_leaves_the_folder(name):
    result = photos.file_name(item("a", name))
    assert Path(result).name == result and not result.startswith(".") and "\\" not in result


@pytest.mark.parametrize(("size", "kind", "suffix"), [(None, "PHOTO", ".HEIC"), (2048, "PHOTO", ".jpg"), (2048, "VIDEO", ".HEIC")])
def test_only_resized_photos_become_jpeg(size, kind, suffix):
    assert Path(photos.file_name(item("a", kind=kind), size)).suffix == suffix


@pytest.mark.parametrize(("size", "kind", "end"), [(None, "PHOTO", "=d"), (2048, "PHOTO", "=w2048-h2048"), (2048, "VIDEO", "=dv")])
def test_the_address_asks_for_the_right_bytes(size, kind, end):
    assert photos.source(item("a", kind=kind), size) == HOST + "a" + end


@pytest.mark.parametrize("host", ["https://evil.example/", "http://lh3.googleusercontent.com/", "https://googleusercontent.com.evil.example/"])
def test_the_token_goes_to_google_only(host):
    with pytest.raises(photos.PhotosError):
        photos.source(item("a", host=host))


def test_waiting_ends_when_the_user_is_done():
    assert photos.wait(StubPhotos(ready_after=2), "s1", 60)


def test_waiting_gives_up_in_time():
    assert not photos.wait(StubPhotos(ready_after=2), "s1", 0)


def test_a_failing_request_is_tried_again():
    answers = [Answer(503), Answer(429), Answer(body={"id": "s1"})]
    http = type("Http", (), {"request": lambda self, *a, **k: answers.pop(0)})()
    assert photos.session(http, "s1") == {"id": "s1"}


@pytest.mark.parametrize(("status", "error", "hint"), [
    (403, {"message": "Google Photos Picker API has not been used in project 1 before or it is disabled."}, "apis/library/photospicker"),
    (400, {"status": "FAILED_PRECONDITION", "message": "x"}, "press Done"),
    (404, {"message": "x"}, "gdrive photos pick"),
])
def test_an_error_names_the_next_step(status, error, hint):
    assert hint in photos.explain(Answer(status, {"error": error}))


def test_a_cut_download_leaves_no_file(tmp_path):
    def cut():
        yield b"half"
        raise OSError("connection lost")
    http = type("Http", (), {"request": lambda self, *a, **k: Answer(chunks=cut())})()
    photos.fetch(http, item("a"), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_pick_with_a_folder_saves_every_item(run, tmp_path):
    run(StubPhotos([item("a"), item("b"), item("c")], ready_after=1), "pick", "-o", str(tmp_path))
    assert len(list(tmp_path.iterdir())) == 3


def test_pick_opens_the_picker(run):
    stub = StubPhotos()
    run(stub, "pick")
    assert ("OPEN", "https://photos.google.com/picker/s1", None) in stub.calls


def test_pick_no_open_leaves_the_browser_alone(run):
    stub = StubPhotos()
    run(stub, "pick", "--no-open")
    assert "OPEN" not in [method for method, _, _ in stub.calls]


def test_pick_sends_the_limit(run):
    stub = StubPhotos()
    run(stub, "pick", "--max", "30")
    assert stub.calls[0][2] == {"pickingConfig": {"maxItemCount": "30"}}


def test_pick_json_gives_the_session(run):
    assert json.loads(run(StubPhotos(), "pick", "--json").output)["session"] == "s1"


def test_an_unfinished_picking_names_the_next_command(run, tmp_path):
    assert "gdrive photos download s1" in run(StubPhotos(ready_after=9), "download", "s1", "-o", str(tmp_path)).output


def test_a_second_download_keeps_what_is_there(run, tmp_path):
    run(StubPhotos([item("a")]), "download", "s1", "-o", str(tmp_path))
    assert json.loads(run(StubPhotos([item("a")]), "download", "s1", "-o", str(tmp_path), "--json").output)["files"][0]["status"] == "kept"


def test_the_session_is_dropped_once_all_is_saved(run, tmp_path):
    stub = StubPhotos([item("a")])
    run(stub, "download", "s1", "-o", str(tmp_path))
    assert stub.calls[-1][0] == "DELETE"


def test_the_session_is_kept_when_an_item_fails(run, tmp_path):
    stub = StubPhotos([item("a"), item("b")], broken="b")
    run(stub, "download", "s1", "-o", str(tmp_path))
    assert "DELETE" not in [method for method, _, _ in stub.calls]


def test_a_failed_item_fails_the_command(run, tmp_path):
    assert run(StubPhotos([item("a"), item("b")], broken="b"), "download", "s1", "-o", str(tmp_path)).exit_code == 1


def test_without_photos_access_the_error_names_connect(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path)
    assert "connect --photos" in CliRunner().invoke(cli.cli, ["photos", "pick"]).output


@pytest.fixture
def consented(monkeypatch, tmp_path):
    """Run the sign-in helper with --photos over a stub consent; gives the scopes asked and the account folder."""
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": "1-a.apps.googleusercontent.com", "client_secret": "x"}}))
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path)
    asked = []

    def consent(_client, scopes, _report, login_hint=None):
        asked.extend(scopes)
        return type("Creds", (), {"to_json": lambda self: json.dumps({"token": "t"})})()
    monkeypatch.setattr(cli.setup, "consent", consent)
    cli._connect_helper("work", str(client), None, photos=True)
    return asked, tmp_path / "accounts" / "work"


def test_photos_sign_in_asks_for_the_picker_alone(consented):
    assert consented[0] == photos.PHOTOS_SCOPES


def test_photos_sign_in_leaves_the_drive_token_alone(consented):
    assert not (consented[1] / "token.json").exists()


def test_photos_token_is_stored_apart(consented):
    assert (consented[1] / "photos_token.json").exists()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
