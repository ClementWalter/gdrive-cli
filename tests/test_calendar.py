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
"""Google Calendar helpers and commands against a stub Calendar service. No network."""

import base64
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import click
import pytest
from click.testing import CliRunner
from google.oauth2.credentials import Credentials

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gdrive_calendar as cal
import gdrive_cli as g

PARIS = ZoneInfo("Europe/Paris")
# Sunday 2026-12-13 15:00 in Paris.
NOW = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)


class _Call:
    def __init__(self, result):
        self._result = result

    def execute(self, num_retries=0):
        return self._result


class StubCalendar:
    """The slice of the Calendar v3 client the CLI calls, over in-memory calendars and events.

    Event pages hold two items so pagination is exercised; writes are recorded.
    """

    PAGE = 2

    def __init__(self, calendars, events, freebusy=None):
        self._calendars = calendars
        self._events = events
        self._freebusy = freebusy or {}
        self.inserted, self.patched, self.deleted, self.listed = [], [], [], []

    def calendarList(self):
        return self

    def events(self):
        return self

    def freebusy(self):
        return self

    def list(self, pageToken=None, maxResults=None, calendarId=None, timeMin=None, timeMax=None, **kwargs):
        if calendarId is None:
            return _Call({"items": self._calendars})
        self.listed.append({"calendarId": calendarId, "timeMin": timeMin, "timeMax": timeMax, **kwargs})
        items = self._events.get(calendarId, [])
        start = int(pageToken or 0)
        end = start + self.PAGE
        return _Call({"items": items[start:end], "nextPageToken": str(end) if end < len(items) else None})

    def get(self, calendarId, eventId):
        return _Call(next(e for e in self._events.get(calendarId, []) if e["id"] == eventId))

    def insert(self, calendarId, body, conferenceDataVersion, sendUpdates):
        self.inserted.append({"calendarId": calendarId, "body": body, "sendUpdates": sendUpdates})
        return _Call({"id": "new1", "status": "confirmed", "htmlLink": "https://calendar.example.com/new1", **body})

    def patch(self, calendarId, eventId, body, sendUpdates, conferenceDataVersion=0):
        self.patched.append({"calendarId": calendarId, "eventId": eventId, "body": body, "sendUpdates": sendUpdates})
        current = self.get(calendarId, eventId).execute()
        return _Call(current | body)

    def delete(self, calendarId, eventId, sendUpdates):
        self.deleted.append((calendarId, eventId, sendUpdates))
        return _Call("")

    def query(self, body):
        return _Call({"calendars": {item["id"]: self._freebusy.get(item["id"], {"busy": []}) for item in body["items"]}})


def _timed(eid, start, end, title="Meeting", **extra):
    return {"id": eid, "summary": title, "status": "confirmed", "start": {"dateTime": start}, "end": {"dateTime": end},
            "htmlLink": f"https://calendar.example.com/{eid}", **extra}


@pytest.fixture
def calendars():
    return [
        {"id": "someone@example.com", "summary": "someone@example.com", "primary": True, "accessRole": "owner",
         "timeZone": "Europe/Paris", "selected": True},
        {"id": "team123@group.calendar.example.com", "summary": "Team events", "accessRole": "reader",
         "timeZone": "Europe/Paris", "selected": True},
        {"id": "holidays@group.calendar.example.com", "summary": "Holidays", "accessRole": "reader",
         "timeZone": "Europe/Paris", "selected": False},
    ]


@pytest.fixture
def invite():
    return _timed("inv1", "2026-12-14T10:00:00+01:00", "2026-12-14T11:00:00+01:00", "Review", attendees=[
        {"email": "boss@example.com", "organizer": True, "responseStatus": "accepted"},
        {"email": "someone@example.com", "self": True, "responseStatus": "needsAction"},
    ])


@pytest.fixture
def stub(calendars, invite):
    primary = [
        _timed("e1", "2026-12-14T09:00:00+01:00", "2026-12-14T09:30:00+01:00", "Standup"),
        invite,
        _timed("e3", "2026-12-15T14:00:00+01:00", "2026-12-15T15:00:00+01:00", "Gone", ),
        {"id": "e4", "summary": "Old", "status": "cancelled", "start": {"date": "2026-12-16"}, "end": {"date": "2026-12-17"}},
    ]
    team = [{"id": "t1", "summary": "Offsite", "status": "confirmed", "start": {"date": "2026-12-14"}, "end": {"date": "2026-12-16"}}]
    busy = {"someone@example.com": {"busy": [{"start": "2026-12-14T09:00:00Z", "end": "2026-12-14T10:00:00Z"}]},
            "primary": {"busy": [{"start": "2026-12-14T08:00:00Z", "end": "2026-12-14T09:00:00Z"}]},
            "stranger@example.com": {"errors": [{"domain": "global", "reason": "notFound"}]}}
    return StubCalendar(calendars, {"someone@example.com": primary, "team123@group.calendar.example.com": team}, busy)


@pytest.fixture
def run(stub, monkeypatch):
    """Invoke the CLI with the stub as the Calendar service and a fixed clock."""
    monkeypatch.setattr(g, "_calendar_service", lambda account: stub)
    monkeypatch.setattr(g, "_cal_now", lambda: NOW)
    monkeypatch.setattr(g, "_get_default_account", lambda: "default")
    monkeypatch.setattr(g, "_maybe_migrate_legacy_config", lambda: None)
    runner = CliRunner()
    return lambda *args: runner.invoke(g.cli, ["--non-interactive", "calendar", *args])


# -- parsing ----------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("now", NOW),
    ("+2d", NOW + timedelta(days=2)),
    ("-3h", NOW - timedelta(hours=3)),
    ("+1w", NOW + timedelta(weeks=1)),
    ("today", datetime(2026, 12, 13, tzinfo=PARIS)),
    ("tomorrow 14:30", datetime(2026, 12, 14, 14, 30, tzinfo=PARIS)),
    ("tomorrow 9:05", datetime(2026, 12, 14, 9, 5, tzinfo=PARIS)),
    ("monday", datetime(2026, 12, 14, tzinfo=PARIS)),
    ("Sunday 08:00", datetime(2026, 12, 13, 8, 0, tzinfo=PARIS)),
    ("2026-12-20", datetime(2026, 12, 20, tzinfo=PARIS)),
    ("2026-12-20 10:00", datetime(2026, 12, 20, 10, 0, tzinfo=PARIS)),
    ("2026-12-20T10:00", datetime(2026, 12, 20, 10, 0, tzinfo=PARIS)),
    ("2026-12-20T10:00:00Z", datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)),
    ("2026-12-20T10:00:00-05:00", datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)),
])
def test_parse_when(text, expected):
    assert cal.parse_when(text, PARIS, NOW) == expected


@pytest.mark.parametrize("text", ["next week", "25:00", "tomorrow at 3", ""])
def test_parse_when_rejects(text):
    with pytest.raises(cal.CalendarError, match="Invalid time"):
        cal.parse_when(text, PARIS, NOW)


@pytest.mark.parametrize("text, minutes", [("30m", 30), ("1h", 60), ("1h30m", 90), ("45", 45), ("2h 15min", 135)])
def test_parse_duration(text, minutes):
    assert cal.parse_duration(text) == timedelta(minutes=minutes)


@pytest.mark.parametrize("text", ["", "h", "soon", "1d"])
def test_parse_duration_rejects(text):
    with pytest.raises(cal.CalendarError, match="Invalid duration"):
        cal.parse_duration(text)


def test_parse_date_weekday():
    assert cal.parse_date("friday", PARIS, NOW) == date(2026, 12, 18)


def test_zone_rejects_unknown():
    with pytest.raises(cal.CalendarError, match="IANA"):
        cal.zone("Mars/Olympus")


def _eid(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize("ref, expected", [
    ("abc123", ("abc123", None)),
    (f"https://www.google.com/calendar/event?eid={_eid('abc123 team@group.calendar.example.com')}",
     ("abc123", "team@group.calendar.example.com")),
    (f"https://calendar.google.com/calendar/u/0/r/eventedit?eid={_eid('abc123 someone@m')}", ("abc123", None)),
])
def test_event_ref(ref, expected):
    assert cal.event_ref(ref) == expected


def test_event_ref_rejects_other_urls():
    with pytest.raises(cal.CalendarError, match="Cannot read an event id"):
        cal.event_ref("https://example.com/page")


# -- normalization ----------------------------------------------------------


def test_event_row_my_response(invite):
    assert cal.event_row(invite, "primary")["myResponse"] == "needsAction"


def test_event_row_drops_rooms():
    event = _timed("x", "2026-12-14T10:00:00Z", "2026-12-14T11:00:00Z",
                   attendees=[{"email": "room@resource.example.com", "resource": True}, {"email": "a@example.com"}])
    assert [a["email"] for a in cal.event_row(event, "primary")["attendees"]] == ["a@example.com"]


def test_event_row_meet_from_conference_data():
    event = _timed("x", "2026-12-14T10:00:00Z", "2026-12-14T11:00:00Z",
                   conferenceData={"entryPoints": [{"entryPointType": "phone", "uri": "tel:+1"},
                                                   {"entryPointType": "video", "uri": "https://meet.example.com/abc"}]})
    assert cal.event_row(event, "primary")["meet"] == "https://meet.example.com/abc"


def test_line_timed(invite):
    assert cal.line(cal.event_row(invite, "primary"), False) == "2026-12-14 Mon 10:00-11:00 +01:00  Review (needsAction)\tinv1"


def test_line_multi_day_all_day_shows_inclusive_last_day():
    event = {"id": "t1", "summary": "Offsite", "status": "confirmed", "start": {"date": "2026-12-14"}, "end": {"date": "2026-12-16"}}
    assert cal.line(cal.event_row(event, "team"), True) == "2026-12-14..2026-12-15 all-day  Offsite\tt1\tteam"


def test_sort_key_all_day_before_timed_same_day(invite):
    all_day = cal.event_row({"id": "a", "start": {"date": "2026-12-14"}, "end": {"date": "2026-12-15"}}, "c")
    timed = cal.event_row(invite, "c")
    assert sorted([timed, all_day], key=cal.sort_key)[0]["id"] == "a"


def test_build_event_all_day():
    body = cal.build_event(title="Off", start=date(2026, 12, 24), end=date(2026, 12, 25))
    assert (body["start"], body["end"]) == ({"date": "2026-12-24"}, {"date": "2026-12-25"})


def test_build_event_meet_request():
    body = cal.build_event(meet=True, request_id="r1")
    assert body == {"conferenceData": {"createRequest": {"requestId": "r1", "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}


def test_merge_attendees_keeps_responses_and_adds():
    current = [{"email": "a@example.com", "responseStatus": "accepted"}, {"email": "b@example.com"}]
    assert cal.merge_attendees(current, ["c@example.com", "A@example.com"], ["b@example.com"]) == [
        {"email": "a@example.com", "responseStatus": "accepted"}, {"email": "c@example.com"}]


def test_merge_attendees_rejects_unknown_removal():
    with pytest.raises(cal.CalendarError, match="Not an attendee: x@example.com"):
        cal.merge_attendees([{"email": "a@example.com"}], [], ["x@example.com"])


def test_set_my_response_needs_an_invitation():
    with pytest.raises(cal.CalendarError, match="not an attendee"):
        cal.set_my_response([{"email": "a@example.com"}], "accepted")


# -- free slots -------------------------------------------------------------


def _paris(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=PARIS)


def test_free_slots_between_meetings():
    busy = [(_paris(14, 10), _paris(14, 11)), (_paris(14, 10, 30), _paris(14, 12)), (_paris(14, 14), _paris(14, 15))]
    slots = cal.free_slots(busy, _paris(14, 0), _paris(15, 0), PARIS, time(9), time(18), timedelta(minutes=30))
    assert slots == [(_paris(14, 9), _paris(14, 10)), (_paris(14, 12), _paris(14, 14)), (_paris(14, 15), _paris(14, 18))]


def test_free_slots_drop_short_gaps():
    busy = [(_paris(14, 9, 20), _paris(14, 18))]
    assert cal.free_slots(busy, _paris(14, 0), _paris(15, 0), PARIS, time(9), time(18), timedelta(minutes=30)) == []


def test_free_slots_skip_weekends():
    # 2026-12-19 and 20 are a weekend.
    slots = cal.free_slots([], _paris(19, 0), _paris(21, 0), PARIS, time(9), time(18), timedelta(hours=1))
    assert slots == []


def test_free_slots_start_at_window_start():
    slots = cal.free_slots([], _paris(14, 16), _paris(14, 23), PARIS, time(9), time(18), timedelta(minutes=30))
    assert slots == [(_paris(14, 16), _paris(14, 18))]


# -- commands ---------------------------------------------------------------


def test_calendar_service_refuses_token_without_calendar_scope(monkeypatch):
    creds = Credentials(token="t", scopes=["https://www.googleapis.com/auth/drive"])
    monkeypatch.setattr(g, "_get_credentials", lambda account: creds)
    with pytest.raises(click.ClickException, match="tick the Google Calendar box"):
        g._calendar_service("work")


def test_calendars_primary_first(run):
    assert [c["name"] for c in json.loads(run("calendars", "--json").output)] == ["someone@example.com", "Holidays", "Team events"]


def test_events_window_default_is_a_week_from_today(run, stub):
    run("events", "--json")
    assert (stub.listed[0]["timeMin"], stub.listed[0]["timeMax"]) == ("2026-12-13T00:00:00+01:00", "2026-12-20T00:00:00+01:00")


def test_events_relative_to_counts_from_from(run, stub):
    run("events", "--from", "monday", "--to", "+1d", "--json")
    assert stub.listed[0]["timeMax"] == "2026-12-15T00:00:00+01:00"


def test_events_expands_recurring_events(run, stub):
    run("events", "--json")
    assert (stub.listed[0]["singleEvents"], stub.listed[0]["orderBy"]) == (True, "startTime")


def test_events_read_every_page(run):
    assert json.loads(run("events", "--json").output)["n"] == 4


def test_agenda_is_an_alias_of_events(run):
    assert json.loads(run("agenda", "--json").output) == json.loads(run("events", "--json").output)


def test_agenda_takes_the_events_options(run):
    assert json.loads(run("agenda", "--from", "monday", "--to", "+1d", "--json").output)["from"] == "2026-12-14T00:00:00+01:00"


def test_agenda_is_hidden_from_calendar_help(run):
    assert "agenda " not in run("--help").output


def test_events_all_merges_shown_calendars_chronologically(run):
    events = json.loads(run("events", "--all", "--json").output)["events"]
    assert [e["id"] for e in events] == ["t1", "e1", "inv1", "e3", "e4"]


def test_events_calendar_by_name(run):
    assert json.loads(run("events", "-c", "team", "--json").output)["calendars"] == ["team123@group.calendar.example.com"]


def test_events_unknown_calendar_names_the_fix(run):
    assert "gdrive calendar calendars" in run("events", "-c", "nope").output


def test_events_colleague_email_is_queried_directly(run, stub):
    run("events", "-c", "colleague@example.com", "--json")
    assert stub.listed[0]["calendarId"] == "colleague@example.com"


def test_events_hide_declined(run, stub):
    stub._events["someone@example.com"][0]["attendees"] = [{"email": "someone@example.com", "self": True, "responseStatus": "declined"}]
    assert "e1" not in [e["id"] for e in json.loads(run("events", "--hide-declined", "--json").output)["events"]]


def test_events_limit(run):
    assert json.loads(run("events", "--limit", "1", "--json").output)["n"] == 1


def test_events_text_one_line_per_event(run):
    assert run("events").output.splitlines()[0] == "2026-12-14 Mon 09:00-09:30 +01:00  Standup\te1"


def test_events_raw_is_the_api_document(run):
    assert json.loads(run("events", "--raw").output)[0]["summary"] == "Standup"


def test_events_to_before_from(run):
    assert "must be after" in run("events", "--from", "tomorrow", "--to", "today").output


def test_events_pretty_keeps_full_ids(run):
    assert "inv1" in run("events", "--pretty").output


def test_event_details_list_attendees(run):
    assert "attendee: boss@example.com [accepted, organizer]" in run("event", "inv1").output


def test_event_batch_json(run):
    assert [e["id"] for e in json.loads(run("event", "e1", "inv1", "--json").output)] == ["e1", "inv1"]


def test_create_without_yes_inserts_nothing(run, stub):
    run("create", "--title", "Sync", "--start", "tomorrow 14:00")
    assert stub.inserted == []


def test_create_dry_run_shows_the_request(run):
    request = json.loads(run("create", "--title", "Sync", "--start", "tomorrow 14:00", "--json").output)["request"]
    assert request["end"] == {"dateTime": "2026-12-14T14:30:00+01:00", "timeZone": "Europe/Paris"}


def test_create_yes_inserts(run, stub):
    run("create", "--title", "Sync", "--start", "tomorrow 14:00", "--duration", "1h", "--attendee", "a@example.com", "--meet", "--yes")
    body = stub.inserted[0]["body"]
    assert (body["start"]["dateTime"], body["end"]["dateTime"], body["attendees"], "conferenceData" in body) == (
        "2026-12-14T14:00:00+01:00", "2026-12-14T15:00:00+01:00", [{"email": "a@example.com"}], True)


def test_create_no_notify(run, stub):
    run("create", "--title", "Sync", "--start", "tomorrow 14:00", "--no-notify", "--yes")
    assert stub.inserted[0]["sendUpdates"] == "none"


def test_create_all_day_end_is_inclusive(run, stub):
    run("create", "--title", "Off", "--start", "2026-12-24", "--end", "2026-12-26", "--all-day", "--yes")
    assert stub.inserted[0]["body"]["end"] == {"date": "2026-12-27"}


def test_create_end_and_duration_conflict(run):
    assert "not both" in run("create", "--title", "x", "--start", "now", "--end", "+1h", "--duration", "1h").output


def test_create_bad_start_names_the_forms(run):
    assert "tomorrow 14:30" in run("create", "--title", "x", "--start", "soonish").output


def test_update_start_keeps_length(run, stub):
    run("update", "inv1", "--start", "2026-12-14 16:00", "--yes")
    assert stub.patched[0]["body"]["end"]["dateTime"] == "2026-12-14T17:00:00+01:00"


def test_update_only_sends_given_fields(run, stub):
    run("update", "inv1", "--title", "Renamed", "--yes")
    assert stub.patched[0]["body"] == {"summary": "Renamed"}


def test_update_add_attendee_keeps_existing(run, stub):
    run("update", "inv1", "--add-attendee", "new@example.com", "--yes")
    assert [a["email"] for a in stub.patched[0]["body"]["attendees"]] == ["boss@example.com", "someone@example.com", "new@example.com"]


def test_update_nothing_to_change(run):
    assert "Nothing to change" in run("update", "inv1").output


def test_update_without_yes_patches_nothing(run, stub):
    run("update", "inv1", "--title", "Renamed")
    assert stub.patched == []


def test_delete_without_yes_deletes_nothing(run, stub):
    run("delete", "e1")
    assert stub.deleted == []


def test_delete_yes(run, stub):
    run("delete", "e1", "e3", "--yes")
    assert stub.deleted == [("someone@example.com", "e1", "all"), ("someone@example.com", "e3", "all")]


def test_delete_cancelled_is_already_deleted(run):
    assert json.loads(run("delete", "e4", "--yes", "--json").output)[0]["result"] == "already deleted"


def test_respond_accept(run, stub):
    run("respond", "inv1", "accept", "--yes")
    assert stub.patched[0]["body"]["attendees"][1] == {"email": "someone@example.com", "self": True, "responseStatus": "accepted"}


def test_respond_without_yes_patches_nothing(run, stub):
    run("respond", "inv1", "decline")
    assert stub.patched == []


def test_respond_unknown_answer(run):
    assert "accept|decline|tentative" in run("respond", "inv1", "perhaps").output


def test_respond_not_invited(run):
    assert "not an attendee" in run("respond", "e1", "accept").output


def test_free_combines_everyone_busy_time(run):
    free = json.loads(run("free", "--who", "someone@example.com", "--from", "2026-12-14", "--to", "+1d", "--json").output)["free"]
    assert free[0] == {"start": "2026-12-14T11:00:00+01:00", "end": "2026-12-14T18:00:00+01:00", "minutes": 420}


def test_free_unreadable_calendar_fails(run):
    assert "stranger@example.com: notFound" in run("free", "--who", "stranger@example.com").output


def test_free_busy_lists_intervals(run):
    busy = json.loads(run("free", "--busy", "--from", "2026-12-14", "--to", "+1d", "--json").output)["busy"]
    assert busy == [{"who": "primary", "start": "2026-12-14T09:00:00+01:00", "end": "2026-12-14T10:00:00+01:00"}]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
