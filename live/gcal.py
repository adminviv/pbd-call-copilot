"""Google Calendar: sign in (read-only), list meetings, and the confirmed-meeting rule.

Any Google account can sign in. The app asks only to READ calendars (no Gmail,
no changes): it sees the signed-in account's own calendar plus every calendar
shared with it, e.g. Andrew's shared calendar when Genevieve signs in.

The switch works on ANY call, on the calendar or not (Genevieve, Dec 23: allow everything
now, add limits later). The calendar gives the call its title, people and agenda. An event
counts as a call when:
  - it isn't cancelled or declined
  - it has a video-call link (Zoom, Teams, Meet, Webex, or Calendly's link to one)
It is the current call from 10 minutes before the start to 15 minutes after the end.

Stored on this computer only: the sign-in token in ~/.pbd-copilot/google_token.json.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email",
          "https://www.googleapis.com/auth/calendar.readonly"]
HOME = Path.home() / ".pbd-copilot"
TOKEN = HOME / "google_token.json"
EARLY_MIN, LATE_MIN = 10, 15          # "the current call": 10 min before start to 15 min after end
OVERRUN_QUIET_S = 300                 # a calendar call past its time: off after 5 min without speech
UNLISTED_QUIET_S = 900                # a call that isn't on the calendar: off after 15 min without speech
LOOK_BACK_DAYS, LOOK_AHEAD_DAYS = 7, 7
VIDEO = re.compile(r"(zoom\.us/|zoomgov\.com/|teams\.microsoft\.com/|teams\.live\.com/|"
                   r"meet\.google\.com/|webex\.com/|"
                   # Calendly's own join link, which forwards to the call (Teams call missed on Dec 22)
                   r"calendly\.com/events/[^/\s]+/(?:microsoft_teams|zoom|google_meet|webex))", re.I)
API = "https://www.googleapis.com/calendar/v3"


# -- sign-in ---------------------------------------------------------------
# Talks to Google directly with Python's standard library (see net.py): the
# google-auth package drags in a compiled encryption library that broke in the
# packaged Mac app ("Symbol not found: _SSL_get0_group_name").
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
REVOKE = "https://oauth2.googleapis.com/revoke"


def _net():
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import net
    return net


def client_config() -> Optional[dict]:
    """The app's Google sign-in client: bundled in the release build, or in the
    user folder while developing. None means calendar sign-in isn't set up."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for path in (root / "google_client.json", HOME / "google_client.json"):
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return None


def _client() -> dict:
    cfg = client_config()
    if not cfg:
        raise RuntimeError("Calendar sign-in isn't set up in this version of the app.")
    return cfg.get("installed") or cfg.get("web")


def _save(tok: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    TOKEN.write_text(json.dumps(tok), encoding="utf-8")
    try:
        os.chmod(TOKEN, 0o600)
    except OSError:
        pass


def _expiry(tok: dict) -> dt.datetime:
    try:
        e = tok.get("expiry", "").replace("Z", "+00:00")
        t = dt.datetime.fromisoformat(e.split(".")[0] + ("+00:00" if "+" not in e else e[e.index("+"):]))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def _access_token() -> Optional[str]:
    """A valid access token, refreshed when needed; None if not signed in."""
    if not TOKEN.exists():
        return None
    tok = json.loads(TOKEN.read_text(encoding="utf-8"))
    if tok.get("token") and _expiry(tok) > dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60):
        return tok["token"]
    if not tok.get("refresh_token"):
        return None
    c = _client()
    net = _net()
    try:
        r = net.post(tok.get("token_uri") or c["token_uri"], form={
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
            "client_id": tok.get("client_id") or c["client_id"],
            "client_secret": tok.get("client_secret") or c["client_secret"]})
    except net.HTTPError as e:
        if e.status in (400, 401):   # revoked or expired: sign in again
            return None
        raise
    tok["token"] = r["access_token"]
    tok["expiry"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(r.get("expires_in", 3600)))).isoformat()
    _save(tok)
    return tok["token"]


def sign_in(timeout_s: int = 300) -> str:
    """Opens Google's sign-in page in the browser; returns the signed-in email."""
    import base64
    import hashlib
    import secrets
    import urllib.parse
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer

    c = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got: Dict[str, str] = {}

    class Reply(BaseHTTPRequestHandler):
        def do_GET(self):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if q.get("state") == state:
                got.update(q)
            ok = "code" in got
            msg = ("Signed in. You can close this tab and go back to PBD Call Copilot." if ok else
                   "Sign-in was not completed. You can close this tab and try again in PBD Call Copilot.")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<html><body style='font-family:sans-serif;padding:40px'><h2>{msg}</h2></body></html>".encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Reply)
    redirect = f"http://127.0.0.1:{server.server_port}/"
    url = c["auth_uri"] + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "code_challenge": challenge, "code_challenge_method": "S256",
        "state": state, "access_type": "offline", "prompt": "consent select_account"})
    webbrowser.open(url)
    server.timeout = 1
    deadline = dt.datetime.now() + dt.timedelta(seconds=timeout_s)
    while not got and dt.datetime.now() < deadline:
        server.handle_request()
    server.server_close()
    if "code" not in got:
        raise RuntimeError("Sign-in was cancelled or timed out." if not got.get("error") else got["error"])
    r = _net().post(c["token_uri"], form={
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect,
        "client_id": c["client_id"], "client_secret": c["client_secret"], "code_verifier": verifier})
    _save({"token": r["access_token"], "refresh_token": r.get("refresh_token", ""),
           "expiry": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(r.get("expires_in", 3600)))).isoformat(),
           "token_uri": c["token_uri"], "client_id": c["client_id"], "client_secret": c["client_secret"],
           "scopes": SCOPES})
    return signed_in_email() or ""


def sign_out() -> None:
    try:
        tok = json.loads(TOKEN.read_text(encoding="utf-8"))
        _net().post(REVOKE, form={"token": tok.get("refresh_token") or tok.get("token", "")})
    except Exception:
        pass
    TOKEN.unlink(missing_ok=True)


def signed_in_email() -> Optional[str]:
    token = _access_token()
    if not token:
        return None
    try:
        return _net().get(USERINFO, token=token).get("email")
    except Exception:
        return None


# -- meetings ------------------------------------------------------------------
class IncompleteCalendar(Exception):
    """Some calendars couldn't be read this time; .items has what could."""
    def __init__(self, items: List[Dict]):
        super().__init__("some calendars could not be read")
        self.items = items


def keep_known(fresh: List[Dict], previous: List[Dict]) -> List[Dict]:
    """After a partial refresh: what was read, plus earlier meetings it doesn't include."""
    seen = {(m["id"], m["start"]) for m in fresh}
    return sorted(fresh + [m for m in previous if (m["id"], m["start"]) not in seen], key=lambda m: m["start"])


def fetch_events(now: Optional[dt.datetime] = None) -> List[Dict]:
    """Timed events from every visible calendar, 7 days back to 7 days ahead,
    one entry per meeting even when it sits on several calendars."""
    token = _access_token()
    if not token:
        return []
    import urllib.parse
    net = _net()
    now = now or dt.datetime.now(dt.timezone.utc)
    lo = (now - dt.timedelta(days=LOOK_BACK_DAYS)).isoformat()
    hi = (now + dt.timedelta(days=LOOK_AHEAD_DAYS)).isoformat()
    cals = net.get(f"{API}/users/me/calendarList", params={"minAccessRole": "reader"}, token=token)
    merged: Dict[str, Dict] = {}
    incomplete = False
    for cal in cals.get("items", []):
        if cal.get("hidden") or cal.get("selected") is False:
            continue
        try:
            r = net.get(f"{API}/calendars/{urllib.parse.quote(cal['id'], safe='')}/events", token=token, params={
                "timeMin": lo, "timeMax": hi, "singleEvents": "true", "orderBy": "startTime", "maxResults": 250})
        except Exception:
            # One calendar failing (network blip, token refresh at the 1-hour mark) must not make
            # its meetings vanish: that switched Andrew off mid-call on Dec 12. Say it's incomplete.
            incomplete = True
            continue
        for ev in r.get("items", []):
            if "dateTime" not in ev.get("start", {}):
                continue   # all-day items aren't calls
            item = summarize(ev, cal["id"], cal.get("summary", ""))
            # One entry per meeting even if it's on several calendars - but every occurrence of a
            # repeating meeting shares one iCalUID, so the occurrence's own start is part of the key.
            # (Keying on iCalUID alone kept only the oldest standup in the window: Dec 7 bug.)
            when = (ev.get("originalStartTime") or ev.get("start") or {}).get("dateTime", "")
            key = f'{ev.get("iCalUID") or ev["id"]}|{when}'
            if key not in merged or (item["confirmed"] and not merged[key]["confirmed"]):
                merged[key] = item
    if incomplete:
        raise IncompleteCalendar(sorted(merged.values(), key=lambda m: m["start"]))
    return sorted(merged.values(), key=lambda m: m["start"])


def outside_host(ev: Dict, calendar_id: str) -> Optional[Dict]:
    """The organiser, when it's someone else who isn't on the guest list. Calendly invites come
    from "noreply@calendly.com" with the host's name and list only the person who booked."""
    host = ev.get("organizer", {})
    email = host.get("email", "").lower()
    if (not email or host.get("self") or email == calendar_id.lower()
            or email.endswith("calendar.google.com")):   # a calendar, not a person
        return None
    if any(a.get("organizer") or a.get("email", "").lower() == email for a in ev.get("attendees", [])):
        return None
    return host


def reply(ev: Dict, calendar_id: str) -> str:
    """The calendar owner's answer: accepted, tentative, declined or needsAction. Events they
    organised, or added to their own calendar without guests, count as accepted."""
    owner = calendar_id.lower()
    people = ev.get("attendees", [])
    me = next((a for a in people if a.get("self") or a.get("email", "").lower() == owner), None)
    status = (me or {}).get("responseStatus")
    organizer = ev.get("organizer", {})
    organised = organizer.get("self") or organizer.get("email", "").lower() == owner
    if status == "declined" or (status and not organised):
        return status
    return "accepted" if organised or not people else "needsAction"


def is_confirmed(ev: Dict, calendar_id: str) -> Tuple[bool, str]:
    """Is this calendar event a call? The rule in the module docstring. Returns (yes, reason if not)."""
    if ev.get("status") == "cancelled":
        return False, "cancelled"
    if reply(ev, calendar_id) == "declined":
        return False, "declined"
    if not video_link(ev):
        return False, "no video-call link"
    return True, ""


def video_link(ev: Dict) -> str:
    if ev.get("hangoutLink"):
        return ev["hangoutLink"]
    for ep in ev.get("conferenceData", {}).get("entryPoints", []):
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    m = VIDEO.search(" ".join([ev.get("location", ""), ev.get("description", "")]))
    return m.group(0) if m else ""


def summarize(ev: Dict, calendar_id: str, calendar_name: str) -> Dict:
    ok, why = is_confirmed(ev, calendar_id)
    people = [a for a in ev.get("attendees", []) if not a.get("resource")]
    host = outside_host(ev, calendar_id)
    if host and (host.get("displayName") or "reply" not in host["email"].lower()):
        people.append(host)
    return {
        "id": ev.get("id"), "title": ev.get("summary") or "(no title)",
        "start": ev["start"]["dateTime"], "end": ev["end"]["dateTime"],
        "calendar": calendar_name, "confirmed": ok, "why_not": why, "reply": reply(ev, calendar_id),
        "attendees": [a.get("displayName") or a.get("email", "").split("@")[0] for a in people],
        "description": re.sub(r"https?://\S+", "", ev.get("description", "") or "")[:800],
    }


def _t(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def active_meeting(meetings: List[Dict], now: Optional[dt.datetime] = None) -> Optional[Dict]:
    """The calendar call going on right now, if any."""
    now = now or dt.datetime.now(dt.timezone.utc)
    open_now = [m for m in meetings if m["confirmed"]
                and _t(m["start"]) - dt.timedelta(minutes=EARLY_MIN) <= now
                <= _t(m["end"]) + dt.timedelta(minutes=LATE_MIN)]
    # One Andrew accepted beats one still unanswered or tentative. Then:
    # a meeting that is actually under way beats one that just ended (still in its grace period)
    # or is about to start; then the one starting closest to now.
    return min(open_now, key=lambda m: (m.get("reply", "accepted") != "accepted",
                                        not (_t(m["start"]) <= now <= _t(m["end"])),
                                        abs((_t(m["start"]) - now).total_seconds())), default=None)


def quiet_too_long(on_calendar: bool, quiet_s: float) -> str:
    """With no calendar call going on: the message to switch off with, or "" to stay on.
    Only silence ends a call, so one that runs over or isn't on the calendar keeps going."""
    if on_calendar:
        return "The meeting has ended, so the Copilot switched off." if quiet_s > OVERRUN_QUIET_S else ""
    return ("Nobody has spoken for 15 minutes, so the Copilot switched off."
            if quiet_s > UNLISTED_QUIET_S else "")


def meeting_context(m: Optional[Dict]) -> str:
    """What Claude is told about the meeting, so explanations fit the whole call."""
    if not m:
        return ""
    who = ", ".join(m["attendees"][:12])
    desc = " ".join(m["description"].split())
    return (f"Meeting: {m['title']}\nInvited: {who}\n" + (f"Agenda/notes: {desc}\n" if desc else ""))
