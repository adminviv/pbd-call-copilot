"""Otter, held by the Copilot itself: no browser tab, no extension.

Andrew signs in to Otter once in a Copilot window ("Connect Otter"); the sign-in is kept on
this computer. When he switches the Copilot on, a hidden window finds the conversation Otter
is transcribing live (Otter joins his calls by itself), opens it, and passes each new word,
with its speaker and the time it was said, to the call. If Otter isn't on the call, nothing
changes: the Copilot transcribes the call itself.

It keeps looking for the whole call, never gives up after one failed check, and records why
it isn't attached (states and counts only, never titles or words) in the log and the call's
diagnostics.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger("copilot")

FOLDER = Path.home() / ".pbd-copilot"
STORAGE = FOLDER / "otter-web"        # Otter's sign-in cookies live here, on this computer only
CONNECTED = FOLDER / "otter_connected"
BASE = "https://otter.ai"
RATE = 16000            # Otter's word positions are in samples at 16 kHz

STABLE_S = 2.5          # unchanged this long: the last words are finished too
HOLD_BACK = 6           # while someone is talking, Otter still corrects the last few words
MIN_SEND = 20           # words sent at a time during a long turn (don't wait for the turn to end)
JS_TIMEOUT_S = 15       # a page that doesn't answer in this time is stuck: open a new one
SEARCH_EVERY_S = 8      # look for Otter's live conversation this often until found
NOT_FOUND_SAY_S = 90    # tell Andrew if Otter isn't attached by then (and keep looking)
CHECK_EVERY_S = 30      # while reading: is it still live?
ENDED_CHECKS = 3        # this many "no longer live" answers in a row, and no new words, = ended

# Otter's own list of conversations (the page's same-origin request, made with his sign-in).
# "Live" is Otter's own rule: RECORDING/PAUSED or live/intermission. An unfinished conversation
# that says neither is opened too if words are already arriving in it.
LIST_JS = r"""(function(){try{
 function get(u){var x=new XMLHttpRequest(); x.open('GET',u,false); x.send(); return x;}
 var x=get('/forward/api/v1/speeches?folder=0&page_size=15&source=owned');
 if(x.status==401||x.status==403) return JSON.stringify({signed_in:false});
 var j=null; try{j=JSON.parse(x.responseText);}catch(e){}
 if(!j||!j.speeches) return JSON.stringify({error:'list answered '+x.status+' without conversations'});
 var now=Date.now()/1000, live=[], seen=[], probes=0;
 function on(s){return s.speech_processing_state==='RECORDING'||s.speech_processing_state==='PAUSED'||s.live_status==='live'||s.live_status==='intermission';}
 function over(s){return s.process_finished||s.live_status==='ended'||s.speech_processing_state==='STOPPED'||s.speech_processing_state==='ALL_DONE';}
 j.speeches.forEach(function(s){
  var age=now-(s.start_time||now); if(age>6*3600||age<-900) return;
  var ok=on(s), n=-1;
  if(!ok&&!over(s)&&probes<3){probes++; try{var d=JSON.parse(get('/forward/api/v1/speech?otid='+encodeURIComponent(s.otid)).responseText).speech||{};
    n=(d.transcripts||[]).length; ok=on(d)||(!over(d)&&n>0);}catch(e){}}
  seen.push({live:s.live_status||'',state:s.speech_processing_state||'',finished:!!s.process_finished,started:!!s.has_started,age_min:Math.round(age/60),blocks:n});
  if(ok) live.push({otid:s.otid,start:s.start_time||0,sure:on(s)});
 });
 return JSON.stringify({signed_in:true,live:live,seen:seen});
}catch(e){return JSON.stringify({error:String(e).slice(0,120)});}})()"""

# The words on a conversation page said after position SINCE: [[speaker, word, position]].
# "timed" is false if the page doesn't carry word positions; then every word is returned.
WORDS_JS = r"""(function(since){var last='',out=[],timed=false,
 rows=[].slice.call(document.querySelectorAll('[data-testid="transcript-bubble-row"]'));
 rows.forEach(function(r){if(r.querySelector('[data-offset]')) timed=true;});
 rows.forEach(function(r){
  var n=r.querySelector('[data-testid="speaker-name"]'), name=n?n.textContent.trim():''; if(name) last=name;
  var b=r.querySelector('[data-id="transcript-bubble"]'); if(!b) return;
  if(timed){[].forEach.call(b.querySelectorAll('[data-offset]'),function(w){
    var o=parseInt(w.getAttribute('data-offset'),10), t=w.textContent.trim(); if(t&&o>since) out.push([name||last,t,o]);});}
  else b.textContent.trim().split(/\s+/).forEach(function(t){if(t) out.push([name||last,t,null]);});
 });
 return JSON.stringify({rows:rows.length,timed:timed,words:out});})(__SINCE__)"""

Word = Tuple[str, str, Optional[float]]     # speaker, word, clock time it was said (None: unknown)


class PageStuck(Exception):
    """The hidden page stopped answering."""


def is_connected() -> bool:
    return CONNECTED.exists()


class Tracker:
    """Turns repeated looks at one conversation into new words, each given once.

    Goes by each word's position in the recording, not by blocks of text: Otter keeps
    correcting and extending a block for minutes, and comparing blocks sent whole blocks
    again (Dec 21). One Tracker is kept per conversation for the whole call, so
    re-opening the page can't replay anything. Pages without word positions are counted instead.
    """

    def __init__(self, start: float = 0):
        self.start = start            # clock time the recording started (Otter's own)
        self.since = -1               # position of the last word given
        self.count: Optional[int] = None   # pages without positions: words already given
        self.tail, self.tail_at = None, 0.0
        self.shift = 0.0

    def update(self, page: Dict, now: float) -> List[Word]:
        words = page.get("words") or []
        if page.get("timed"):
            if self.count is not None and words:      # positions appeared later: go on from here
                self.count, self.since = None, max(w[2] for w in words)
            new = [w for w in words if w[2] is not None and w[2] > self.since]
        else:
            if self.count is None:     # no times: what was said before now can't be placed, so skip it
                if words:
                    self.count = len(words)
                return []
            if len(words) < self.count and len(words) > 0.9 * self.count:
                self.count = len(words)     # Otter corrected some words away
            new = words[self.count:]
        if not new:
            self.tail = None
            return []
        tail = (len(new), new[-1][1])
        if tail != self.tail:
            self.tail, self.tail_at = tail, now
        if now - self.tail_at < STABLE_S:            # still talking
            keep = len(new) - HOLD_BACK
            if keep < MIN_SEND:
                return []
            new = new[:keep]
        if not page.get("timed"):
            self.count += len(new)
            return [(w[0], w[1], None) for w in new]
        self.since = max(w[2] for w in new)
        self._set_clock(new[-1][2], now)
        return [(w[0], w[1], self.start + self.shift + w[2] / RATE) for w in new]

    def _set_clock(self, newest: int, now: float) -> None:
        """Words just said must come out as 'just now'. Corrects a wrong start time, a computer
        clock that is off, or time Otter spent paused."""
        behind = now - (self.start + self.shift + newest / RATE)
        if behind < -2 or behind > 60:
            self.shift += behind - 3


class OtterLink:
    def __init__(self, emit: Callable[[dict], None]):
        self.emit = emit
        self.win = None
        self.replacing = False
        self.win_lock = threading.RLock()
        self.run: Optional[threading.Event] = None     # set = that call's reader must stop
        self.thread: Optional[threading.Thread] = None

    # -- one window, created on first use, hidden except for signing in ----------
    def _window(self, url: str, visible: bool):
        import webview
        with self.win_lock:
            if self.win is None:
                win = webview.create_window("Connect Otter - PBD Call Copilot", url, hidden=not visible,
                                            width=520, height=760)
                win.events.closing += self._closing
                self.win = win
                time.sleep(1)
            else:
                self.win.load_url(url)
                (self.win.show if visible else self.win.hide)()
            return self.win

    def _closing(self):
        # Andrew closing the sign-in window only hides it: the hidden reader still needs it
        if self.replacing:
            return True
        try:
            self.win.hide()
        except Exception:
            pass
        return False

    def _drop_window(self) -> None:
        """Forget a stuck window; the next _window() opens a fresh one (the sign-in is kept)."""
        with self.win_lock:
            win, self.win = self.win, None
            if win is None:
                return
            self.replacing = True

            def destroy():
                try:
                    win.destroy()
                except Exception:
                    pass
            t = threading.Thread(target=destroy, name="otter-close", daemon=True)
            t.start()
            t.join(5)
            self.replacing = False

    def _js(self, code: str):
        """Run a script in the page. On Windows this call never returns if the page changes
        underneath it, so it runs aside and is given up on after JS_TIMEOUT_S."""
        box: Dict = {}
        win = self.win

        def ask():
            try:
                raw = win.evaluate_js(code)
                box["v"] = json.loads(raw) if isinstance(raw, str) else raw
            except Exception as e:
                box["e"] = type(e).__name__
        t = threading.Thread(target=ask, name="otter-js", daemon=True)
        t.start()
        t.join(JS_TIMEOUT_S)
        if t.is_alive():
            raise PageStuck("no answer from the page")
        return box["v"] if isinstance(box.get("v"), dict) else {"error": "page: " + box.get("e", "no result")}

    def _url(self) -> str:
        try:
            return str(self.win.get_current_url() or "")
        except Exception:
            return ""

    # -- "Connect Otter" -------------------------------------------------------
    def connect(self) -> None:
        threading.Thread(target=self._connect, name="otter-connect", daemon=True).start()

    def _connect(self) -> None:
        self._window(BASE + "/signin", visible=True)
        for _ in range(600):                     # up to 10 minutes to sign in
            time.sleep(1)
            if "/home" in self._url() or "/my-notes" in self._url():
                FOLDER.mkdir(exist_ok=True)
                CONNECTED.write_text("1", encoding="utf-8")
                self.win.hide()
                log.info("otter: connected")
                self.emit({"type": "otter", "connected": True,
                           "message": "Otter is connected. On calls Otter joins, the Copilot will use its transcript."})
                return
        self.win.hide()

    def disconnect(self) -> None:
        CONNECTED.unlink(missing_ok=True)
        self.emit({"type": "otter", "connected": False, "message": "Otter disconnected."})

    # -- during a call -----------------------------------------------------------
    def start(self, on_words: Callable[[List[Word]], object], note: Callable[..., None] = lambda *a, **k: None) -> None:
        """note(kind, **info): technical events for the call's diagnostics (never words)."""
        self.stop()
        if not is_connected():
            note("otter", state="not connected")
            self.emit({"type": "otter", "connected": False, "message":
                       "Otter isn't connected, so the Copilot is transcribing the call itself. "
                       "Click Connect Otter to use Otter's transcript."})
            return
        run, before = threading.Event(), self.thread
        self.run = run
        self.thread = threading.Thread(target=self._run, args=(run, before, on_words, note), name="otter", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.run:
            self.run.set()

    def _run(self, run: threading.Event, before: Optional[threading.Thread], on_words, note) -> None:
        if before and before.is_alive():       # switched off and on again quickly
            before.join(JS_TIMEOUT_S + 5)
        call = _Call(self, run, on_words, note)
        while not run.is_set():
            try:
                call.follow()
            except PageStuck:
                call.say("page stuck, opening a new one")
                self._drop_window()
            except Exception as e:             # never stop looking because of one failure
                log.exception("otter reader: retrying")
                call.say("error " + type(e).__name__)
                self._drop_window()
            run.wait(3)
        if self.run is run and self.win is not None:
            try:
                self.win.load_url("about:blank")
            except Exception:
                pass


class _Call:
    """Following Otter through one call: find the live conversation, read it, find it again if needed."""

    def __init__(self, link: OtterLink, run: threading.Event, on_words, note):
        self.link, self.run, self.on_words, self.note = link, run, on_words, note
        self.t0 = time.time()
        self.trackers: Dict[str, Tracker] = {}
        self.ended: set = set()                # conversations that finished during this call
        self.last_said = None
        self.told = self.attached = False

    def say(self, state: str, **info) -> None:
        """Log a change of state once (states and counts only)."""
        key = (state, re.sub(r'"age_min": -?\d+', "", str(info.get("seen"))))
        if key != self.last_said:
            self.last_said = key
            log.info("otter: %s %s", state, json.dumps(info))
            self.note("otter", state=state, **info)

    def _signed_out(self, found: Dict) -> bool:
        url = self.link._url()
        if found.get("signed_in") is not False and "/signin" not in url and "/login" not in url:
            return False
        CONNECTED.unlink(missing_ok=True)
        self.say("signed out")
        self.link.emit({"type": "otter", "connected": False, "message":
                        "Otter has signed you out, so the Copilot is transcribing the call itself. "
                        "Click Connect Otter to sign in again."})
        self.run.set()
        return True

    def _tell(self, reason: str) -> None:
        if not self.told and not self.attached and time.time() - self.t0 > NOT_FOUND_SAY_S:
            self.told = True
            self.link.emit({"type": "otter", "connected": True, "message":
                            f"Not using Otter on this call yet: {reason} The Copilot is transcribing the call "
                            "itself and will switch to Otter if it can."})

    def follow(self) -> None:
        self.link._window(BASE + "/home", visible=False)
        failures = 0
        while not self.run.wait(3 if failures == 0 else SEARCH_EVERY_S):
            found = self.link._js(LIST_JS)
            if self._signed_out(found):
                return
            if found.get("error"):
                failures += 1
                self.say("can't read the list", why=found["error"], url=self.link._url().split("?")[0][:60])
                self._tell("Otter's page isn't answering.")
                if failures % 3 == 0:
                    self.link._window(BASE + "/home", visible=False)
                continue
            live = [c for c in found.get("live") or [] if c["otid"] not in self.ended]
            if not live:
                failures += 1
                self.say("no live conversation", seen=json.dumps(found.get("seen") or []))
                self._tell("Otter doesn't show a live transcript for it.")
                continue
            failures = 0
            conv = max(live, key=lambda c: (bool(c.get("sure")), c.get("start") or 0))
            self._read(conv)
            if not self.run.is_set():
                self.link._window(BASE + "/home", visible=False)

    def _read(self, conv: Dict) -> None:
        otid = conv["otid"]
        self.say("opening the live conversation", sure=bool(conv.get("sure")))
        self.link.win.load_url(f"{BASE}/u/{otid}?view=transcript")
        tracker = self.trackers.setdefault(otid, Tracker(conv.get("start") or time.time()))
        opened = last_words = last_check = time.time()
        gone = bad = 0
        while not self.run.wait(1):
            now = time.time()
            page = self.link._js(WORDS_JS.replace("__SINCE__", str(tracker.since)))
            if page.get("error"):
                bad += 1
                if bad >= 20:
                    self.say("the conversation page isn't readable", why=page["error"])
                    return
            else:
                bad = 0
                new = tracker.update(page, now)
                if new and not self.run.is_set():
                    last_words = now
                    if not self.attached:
                        self.attached = True
                    self.say("reading", timed=bool(page.get("timed")))
                    self.on_words(new)
                elif not page.get("rows") and now - max(opened, last_words) > 45:
                    self.say("the conversation page shows no transcript")
                    self._tell("Otter's page shows no transcript for it.")
                    return                      # open it again
            if now - last_check < CHECK_EVERY_S:
                continue
            last_check = now
            found = self.link._js(LIST_JS)
            if self._signed_out(found):
                return
            if found.get("error"):
                continue                        # a failed check says nothing about the call
            live = found.get("live") or []
            here = [c for c in live if c["otid"] == otid]
            newer = [c for c in live if c.get("sure") and c["otid"] not in self.ended
                     and (c.get("start") or 0) > (conv.get("start") or 0)]
            quiet = now - last_words > 60
            if quiet and here and now - opened > 90:     # a frozen page looks the same as a silence
                opened = now
                self.link.win.load_url(f"{BASE}/u/{otid}?view=transcript")
            gone = 0 if (here or not quiet) else gone + 1
            if gone >= ENDED_CHECKS or (newer and quiet):
                self.say("that conversation ended")
                self.ended.add(otid)
                return
