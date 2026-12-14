"""Google Calendar helpers: time parsing, event normalization, request bodies and free-slot search.

Pure functions over Calendar API v3 documents, so the click commands in
gdrive_cli.py stay thin and these stay testable without a network.
"""

import base64
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar"]
RESPONSES = {"accept": "accepted", "decline": "declined", "tentative": "tentative", "maybe": "tentative"}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_RELATIVE = re.compile(r"([+-])(\d+)([mhdw])")
_DURATION = re.compile(r"(?:(\d+)h)?\s*(?:(\d+)m(?:in)?)?")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


class CalendarError(ValueError):
    """A user input or API answer problem whose message names the fix."""


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CalendarError(f"Unknown time zone '{name}'; use an IANA name such as Europe/Paris.") from exc


def parse_duration(text: str) -> timedelta:
    """`30m`, `1h`, `1h30m`, or bare minutes (`45`)."""
    s = text.strip().lower()
    if s.isdigit():
        return timedelta(minutes=int(s))
    match = _DURATION.fullmatch(s)
    if not s or not match or not any(match.groups()):
        raise CalendarError(f"Invalid duration '{text}'; use e.g. 30m, 1h or 1h30m.")
    return timedelta(hours=int(match[1] or 0), minutes=int(match[2] or 0))


def _day(word: str, today: date) -> date | None:
    """today / tomorrow / yesterday / a weekday (its next occurrence, today included) / YYYY-MM-DD."""
    if word == "today":
        return today
    if word == "tomorrow":
        return today + timedelta(days=1)
    if word == "yesterday":
        return today - timedelta(days=1)
    if word in WEEKDAYS:
        return today + timedelta(days=(WEEKDAYS.index(word) - today.weekday()) % 7)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", word):
        return date.fromisoformat(word)
    return None


def parse_when(text: str, tz: ZoneInfo, now: datetime) -> datetime:
    """An aware datetime from what a user types.

    Accepts `now`, `+2d` / `-3h` / `+30m` / `+1w`, `today`, `tomorrow`, a
    weekday, `YYYY-MM-DD`, any of those followed by `HH:MM`, or RFC 3339.
    Naive values are read in `tz`.
    """
    s = text.strip().lower()
    # `2026-12-14T10:00` reads like `2026-12-14 10:00`; an offset falls through to fromisoformat.
    s = re.sub(r"^(\d{4}-\d{2}-\d{2})t", r"\1 ", s)
    if s == "now":
        return now
    rel = _RELATIVE.fullmatch(s)
    if rel:
        delta = timedelta(**{_UNITS[rel[3]]: int(rel[2])})
        return now + delta if rel[1] == "+" else now - delta
    parts = s.split()
    local_today = now.astimezone(tz).date()
    day = _day(parts[0], local_today) if parts else None
    if day and len(parts) == 1:
        return datetime.combine(day, time(), tz)
    if day and len(parts) == 2 and re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", parts[1]):
        return datetime.combine(day, time.fromisoformat(parts[1].zfill(5) if len(parts[1]) == 4 else parts[1]), tz)
    try:
        parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        raise CalendarError(
            f"Invalid time '{text}'; use e.g. 2026-12-14T10:00, '2026-12-14 10:00', 'tomorrow 14:30', monday, today, +2d or now."
        )
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def parse_date(text: str, tz: ZoneInfo, now: datetime) -> date:
    """A calendar day for all-day events: `YYYY-MM-DD`, today, tomorrow, a weekday."""
    day = _day(text.strip().lower(), now.astimezone(tz).date())
    if day is None:
        raise CalendarError(f"Invalid day '{text}' for an all-day event; use YYYY-MM-DD, today, tomorrow or a weekday.")
    return day


def rfc3339(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def instant(text: str) -> datetime:
    """An aware datetime from an API timestamp (`Z` or an offset)."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def event_ref(ref: str) -> tuple[str, str | None]:
    """(event id, calendar id or None) from an id or a Google Calendar event URL.

    The URL's `eid` is base64url of "<event id> <calendar id>"; Google shortens
    a gmail.com calendar to `@m`, which is left to --calendar.
    """
    match = re.search(r"[?&]eid=([A-Za-z0-9_-]+)", ref)
    if not match:
        if "/" in ref or " " in ref:
            raise CalendarError(f"Cannot read an event id from '{ref}'; pass the event id or its Google Calendar link.")
        return ref, None
    token = match[1]
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    except (ValueError, UnicodeDecodeError) as exc:
        raise CalendarError(f"The link's eid '{token}' is not a Google Calendar event id.") from exc
    event_id, _, calendar = decoded.partition(" ")
    full_calendar = calendar if "@" in calendar and not calendar.endswith("@m") else None
    return event_id, full_calendar


def _when(field: dict | None) -> tuple[str | None, bool]:
    field = field or {}
    if "date" in field:
        return field["date"], True
    return field.get("dateTime"), False


def meet_link(event: dict) -> str | None:
    if event.get("hangoutLink"):
        return event["hangoutLink"]
    for point in (event.get("conferenceData") or {}).get("entryPoints", []):
        if point.get("entryPointType") == "video":
            return point.get("uri")
    return None


def event_row(event: dict, calendar: str) -> dict:
    """The fields an agent acts on, with stable keys; times keep the offset Google returned."""
    start, all_day = _when(event.get("start"))
    end, _ = _when(event.get("end"))
    attendees = [
        {
            "email": a.get("email"),
            "name": a.get("displayName"),
            "response": a.get("responseStatus"),
            "optional": bool(a.get("optional")),
            "organizer": bool(a.get("organizer")),
            "self": bool(a.get("self")),
        }
        for a in event.get("attendees", [])
        if not a.get("resource")
    ]
    me = next((a for a in attendees if a["self"]), None)
    return {
        "id": event.get("id"),
        "calendar": calendar,
        "title": event.get("summary") or "(no title)",
        "start": start,
        "end": end,
        "allDay": all_day,
        "status": event.get("status"),
        "myResponse": me["response"] if me else None,
        "location": event.get("location"),
        "organizer": (event.get("organizer") or {}).get("email"),
        "attendees": attendees,
        "meet": meet_link(event),
        "description": event.get("description"),
        "recurringEventId": event.get("recurringEventId"),
        "recurrence": event.get("recurrence"),
        "attachments": [{"title": f.get("title"), "url": f.get("fileUrl"), "fileId": f.get("fileId")} for f in event.get("attachments", [])],
        "url": event.get("htmlLink"),
        "updated": event.get("updated"),
    }


def sort_key(row: dict) -> tuple:
    """Chronological across calendars; an all-day date sorts before timed events of that day."""
    start = row["start"] or ""
    if row["allDay"]:
        return (start, "", row["id"] or "")
    moment = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return (start[:10], moment.astimezone(timezone.utc).isoformat(), row["id"] or "")


def when_text(row: dict) -> str:
    """`2026-12-14 Mon 10:00-11:00 +01:00`, or `2026-12-24..2026-12-25 all-day`."""
    if row["allDay"]:
        last = date.fromisoformat(row["end"]) - timedelta(days=1) if row["end"] else None
        when = row["start"] if not last or last.isoformat() == row["start"] else f"{row['start']}..{last.isoformat()}"
        when += " all-day"
    else:
        start = datetime.fromisoformat(row["start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(row["end"].replace("Z", "+00:00"))
        offset = start.strftime("%z")
        offset = f"{offset[:3]}:{offset[3:]}" if offset else ""
        end_text = end.strftime("%H:%M") if end.date() == start.date() else end.strftime("%Y-%m-%d %H:%M")
        when = f"{start.strftime('%Y-%m-%d %a %H:%M')}-{end_text} {offset}"
    return when


def line(row: dict, show_calendar: bool) -> str:
    """One compact line: when, title, my response, then the ids tab-separated."""
    when = when_text(row)
    extras = []
    if row["myResponse"] and row["myResponse"] != "accepted":
        extras.append(row["myResponse"])
    if row["status"] == "cancelled":
        extras.append("cancelled")
    tail = f" ({', '.join(extras)})" if extras else ""
    ids = [row["id"]] + ([row["calendar"]] if show_calendar else [])
    return f"{when}  {row['title']}{tail}\t" + "\t".join(ids)


def build_event(
    *,
    title: str | None = None,
    start: datetime | date | None = None,
    end: datetime | date | None = None,
    tz_name: str | None = None,
    attendees: list[str] = (),
    description: str | None = None,
    location: str | None = None,
    meet: bool = False,
    request_id: str | None = None,
    recurrence: list[str] = (),
) -> dict:
    """An events.insert / events.patch body with only the fields given."""
    body: dict = {}
    if title is not None:
        body["summary"] = title
    for key, value in (("start", start), ("end", end)):
        if isinstance(value, datetime):
            body[key] = {"dateTime": rfc3339(value)} | ({"timeZone": tz_name} if tz_name else {})
        elif isinstance(value, date):
            body[key] = {"date": value.isoformat()}
    if attendees:
        body["attendees"] = [{"email": email} for email in attendees]
    if description is not None:
        body["description"] = description
    if location is not None:
        body["location"] = location
    if meet:
        body["conferenceData"] = {"createRequest": {"requestId": request_id, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    if recurrence:
        body["recurrence"] = list(recurrence)
    return body


def merge_attendees(current: list[dict], add: list[str], remove: list[str]) -> list[dict]:
    """The full attendee list for a patch (the API replaces the array), keeping existing responses."""
    gone = {e.casefold() for e in remove}
    unknown = gone - {(a.get("email") or "").casefold() for a in current}
    if unknown:
        raise CalendarError(f"Not an attendee: {', '.join(sorted(unknown))}.")
    kept = [a for a in current if (a.get("email") or "").casefold() not in gone]
    known = {(a.get("email") or "").casefold() for a in kept}
    return kept + [{"email": e} for e in add if e.casefold() not in known]


def set_my_response(attendees: list[dict], response: str) -> list[dict]:
    """The attendee list with the `self` attendee's response changed."""
    if not any(a.get("self") for a in attendees):
        raise CalendarError("You are not an attendee of this event, so there is no invitation to answer.")
    return [a | {"responseStatus": response} if a.get("self") else a for a in attendees]


def merge_busy(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def free_slots(
    busy: list[tuple[datetime, datetime]],
    window_start: datetime,
    window_end: datetime,
    tz: ZoneInfo,
    day_start: time,
    day_end: time,
    minimum: timedelta,
    weekends: bool = False,
) -> list[tuple[datetime, datetime]]:
    """Gaps of at least `minimum` inside working hours (in `tz`) that no busy interval touches."""
    blocked = merge_busy(busy)
    slots = []
    day = window_start.astimezone(tz).date()
    while day <= window_end.astimezone(tz).date():
        if weekends or day.weekday() < 5:
            cursor = max(datetime.combine(day, day_start, tz), window_start)
            stop = min(datetime.combine(day, day_end, tz), window_end)
            for b_start, b_end in blocked:
                if b_end <= cursor or b_start >= stop:
                    continue
                if b_start - cursor >= minimum:
                    slots.append((cursor, b_start))
                cursor = max(cursor, b_end)
            if stop - cursor >= minimum:
                slots.append((cursor, stop))
        day += timedelta(days=1)
    return slots
