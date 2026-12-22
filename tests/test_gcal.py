"""Checks which calendar events count as calls without any Google account.

    python tests/test_gcal.py
"""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import gcal  # noqa: E402

CAL = "owner@example.org"
ZOOM = "https://us02web.zoom.us/j/123"


def event(**kw):
    ev = {"status": "confirmed", "summary": "Lab call",
          "start": {"dateTime": "2026-10-28T15:00:00Z"}, "end": {"dateTime": "2026-10-28T15:30:00Z"},
          "organizer": {"email": "researcher@uni.edu"},
          "attendees": [{"email": CAL, "responseStatus": "accepted"},
                        {"email": "researcher@uni.edu", "responseStatus": "accepted"}],
          "location": ZOOM}
    ev.update(kw)
    return ev


def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got!r}, want {want!r})"))
    return ok


results = [
    check("accepted Zoom call with 2 people is confirmed", gcal.is_confirmed(event(), CAL), (True, "")),
    check("cancelled event", gcal.is_confirmed(event(status="cancelled"), CAL)[0], False),
    check("own event with a video link and no other guest is a call", gcal.is_confirmed(event(organizer={"email": CAL}, attendees=[{"email": CAL, "responseStatus": "accepted"}]), CAL)[0], True),
    check("declined", gcal.is_confirmed(event(attendees=[{"email": CAL, "responseStatus": "declined"},
                                                          {"email": "x@y.org"}]), CAL)[1], "declined"),
    check("not answered yet is still a call", gcal.is_confirmed(event(attendees=[{"email": CAL, "responseStatus": "needsAction"},
                                                              {"email": "x@y.org"}]), CAL), (True, "")),
    check("organiser counts as accepted",
          gcal.is_confirmed(event(organizer={"email": CAL}, attendees=[{"email": CAL}, {"email": "x@y.org"}]), CAL)[0], True),
    check("no video link", gcal.is_confirmed(event(location="Room 4"), CAL)[1], "no video-call link"),
    check("Google Meet link counts", gcal.is_confirmed(event(location="", hangoutLink="https://meet.google.com/abc"), CAL)[0], True),
    check("Teams link in description counts",
          gcal.is_confirmed(event(location="", description="Join: https://teams.microsoft.com/l/meetup"), CAL)[0], True),
]

# Calendly: the invite lists only the person who booked, and links to calendly.com (the Dec 22 Teams call)
def calendly(kind="microsoft_teams", status="accepted", **kw):
    return event(organizer={"email": "noreply@calendly.com", "displayName": "Sam Host"},
                 attendees=[{"email": CAL, "self": True, "responseStatus": status}],
                 location=f"https://calendly.com/events/abc-123/{kind}", **kw)


manage = "Cancel: https://calendly.com/cancellations/abc Reschedule: https://calendly.com/reschedulings/abc"
results += [check(f"Calendly {k} booking is confirmed", gcal.is_confirmed(calendly(k), CAL), (True, ""))
            for k in ("microsoft_teams", "zoom", "google_meet", "webex")]
results += [
    check("Calendly booking names the host", gcal.summarize(calendly(), CAL, "Owner")["attendees"], ["owner", "Sam Host"]),
    check("declined Calendly booking", gcal.is_confirmed(calendly(status="declined"), CAL)[1], "declined"),
    check("Calendly in-person booking has no video link",
          gcal.is_confirmed({**calendly(description=manage), "location": "12 Main St"}, CAL)[1], "no video-call link"),
    check("own event with a Zoom link and no guests is a call (Peroxiclub, RAO)",
          gcal.is_confirmed(event(organizer={"email": CAL, "self": True}, attendees=[]), CAL), (True, "")),
    check("own event without a link isn't a call",
          gcal.is_confirmed(event(organizer={"email": CAL, "self": True}, attendees=[], location=""), CAL)[0], False),
    check("a secondary calendar isn't a person",
          gcal.summarize(event(organizer={"email": "x@group.calendar.google.com"},
                               attendees=[{"email": CAL, "responseStatus": "accepted"}]), CAL, "Owner")["attendees"], ["owner"]),
    check("replies", [gcal.reply(calendly(status=x), CAL) for x in ("accepted", "tentative", "needsAction", "declined")],
          ["accepted", "tentative", "needsAction", "declined"]),
]

m = gcal.summarize(event(), CAL, "Owner")
at = lambda h, mi: dt.datetime(2026, 10, 28, h, mi, tzinfo=dt.timezone.utc)  # noqa: E731
results += [
    check("not the current call 11 min before start", gcal.active_meeting([m], at(14, 49)), None),
    check("the current call 10 min before start", gcal.active_meeting([m], at(14, 50)) is m, True),
    check("the current call during the meeting", gcal.active_meeting([m], at(15, 20)) is m, True),
    check("the current call 15 min after the end", gcal.active_meeting([m], at(15, 45)) is m, True),
    check("not the current call 16 min after the end", gcal.active_meeting([m], at(15, 46)), None),
    check("an event without a video link never names the call",
          gcal.active_meeting([gcal.summarize(event(location="Room 4"), CAL, "Owner")], at(15, 10)), None),
    check("meeting context names title and people", "Lab call" in gcal.meeting_context(m) and "researcher" in gcal.meeting_context(m), True),
]

# Repeating meetings: every occurrence shares one iCalUID (the Dec 7 standup bug)
def occurrence(day, hour, uid="standup-series"):
    return event(iCalUID=uid, id=f"{uid}_{day}", summary="Andrew <> Genevieve standup",
                 start={"dateTime": f"2026-12-{day:02d}T{hour:02d}:00:00Z"},
                 end={"dateTime": f"2026-12-{day:02d}T{hour:02d}:30:00Z"},
                 originalStartTime={"dateTime": f"2026-12-{day:02d}T17:00:00Z"})


class FakeNet:
    HTTPError = Exception
    def __init__(self, cals): self.cals = cals
    def get(self, url, **kw):
        if url.endswith("/calendarList"):
            return {"items": [{"id": c, "summary": c} for c in self.cals]}
        return {"items": self.cals[[c for c in self.cals if c.replace("@", "%40") in url][0]]}


series = [occurrence(3, 17), occurrence(4, 17), occurrence(7, 18)]   # Dec 7 moved from 12 to 1 PM ET
gcal._access_token = lambda: "token"
gcal._net = lambda: FakeNet({CAL: series, "shared@example.org": [occurrence(7, 18)]})
found = gcal.fetch_events(dt.datetime(2026, 12, 7, 18, 5, tzinfo=dt.timezone.utc))
results += [
    check("every occurrence of a repeating meeting is kept", len(found), 3),
    check("the moved Dec 7 standup is the active meeting at 1:05 PM ET",
          (gcal.active_meeting(found, dt.datetime(2026, 12, 7, 18, 5, tzinfo=dt.timezone.utc)) or {}).get("start"),
          "2026-12-07T18:00:00Z"),
]
earlier = gcal.summarize(event(summary="Zollie call", start={"dateTime": "2026-12-07T17:15:00Z"},
                               end={"dateTime": "2026-12-07T17:55:00Z"}), CAL, "Owner")
now_on = gcal.summarize(occurrence(7, 18), CAL, "Owner")
results += [
    check("a meeting under way beats one that just ended (still in its 15-min grace)",
          gcal.active_meeting([earlier, now_on], dt.datetime(2026, 12, 7, 18, 5, tzinfo=dt.timezone.utc)) is now_on, True),
]

maybe = gcal.summarize(event(summary="Webinar", organizer={"email": "host@x.org"},
                             attendees=[{"email": CAL, "responseStatus": "needsAction"}]), CAL, "Owner")
results += [
    check("an accepted call beats an unanswered one at the same time",
          gcal.active_meeting([maybe, m], at(15, 10)) is m, True),
    check("calendar call: stays on through 4 min of silence", gcal.quiet_too_long(True, 240), ""),
    check("calendar call: off after 5 min of silence past its time", bool(gcal.quiet_too_long(True, 301)), True),
    check("unlisted call: stays on through 14 min of silence", gcal.quiet_too_long(False, 840), ""),
    check("unlisted call: off after 15 min of silence", bool(gcal.quiet_too_long(False, 901)), True),
]

# Dec 12: a calendar refresh that half-fails must not make the running meeting disappear
msa = {"id": "msa", "start": "2026-12-12T16:00:00Z", "end": "2026-12-12T17:00:00Z", "confirmed": True}
other = {"id": "x", "start": "2026-12-12T19:00:00Z", "end": "2026-12-12T19:30:00Z", "confirmed": True}
results += [
    check("partial refresh keeps the meeting it couldn't re-read", [m["id"] for m in gcal.keep_known([other], [msa, other])], ["msa", "x"]),
    check("partial refresh has no duplicates", len(gcal.keep_known([msa, other], [msa, other])), 2),
]

print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if all(results) else 1)
