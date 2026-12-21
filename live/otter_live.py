"""Otter, held by the Copilot itself: no browser tab, no extension.

Andrew signs in to Otter once in a Copilot window ("Connect Otter"); the sign-in is kept on
this computer. When he switches the Copilot on, a hidden window finds the conversation Otter
is transcribing live (Otter joins his calls by itself), opens it, and passes each finished
line, with the speaker's name, to the call. If Otter isn't on the call, nothing changes: the
Copilot transcribes the call itself.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

log = logging.getLogger("copilot")

FOLDER = Path.home() / ".pbd-copilot"
STORAGE = FOLDER / "otter-web"        # Otter's sign-in cookies live here, on this computer only
CONNECTED = FOLDER / "otter_connected"
BASE = "https://otter.ai"
STABLE_S = 3.0          # the newest block counts as finished after 3 s without change
SEARCH_EVERY_S = 10     # look for Otter's live conversation this often until found
NOT_FOUND_SAY_S = 150   # say once if Otter hasn't appeared on the call by then

# Otter's own list of conversations (the page's same-origin request, made with his sign-in)
LIST_JS = r"""(function(){try{
 var x=new XMLHttpRequest(); x.open('GET','/forward/api/v1/speeches?folder=0&page_size=10&source=owned',false); x.send();
 if(x.status==401||x.status==403) return JSON.stringify({signed_in:false});
 var j=JSON.parse(x.responseText), now=Date.now()/1000;
 var live=(j.speeches||[]).filter(function(s){return s.live_status && s.live_status!=='none' && !s.process_finished
   && (!s.start_time || now-s.start_time < 6*3600);});
 return JSON.stringify({signed_in:true, live:live.map(function(s){return {otid:s.otid,title:s.title,start:s.start_time};})});
}catch(e){return JSON.stringify({error:String(e)});}})()"""

# The transcript blocks on a conversation page: [{id, speaker, text}], oldest first
ROWS_JS = r"""(function(){var last='';return JSON.stringify([].slice.call(document.querySelectorAll('[data-testid="transcript-bubble-row"]')).map(function(r){
 var n=r.querySelector('[data-testid="speaker-name"]'), name=n?n.innerText.trim():''; if(name) last=name;
 var b=r.querySelector('[data-id="transcript-bubble"]'), id=(b&&b.getAttribute('data-uuid'))||r.id;
 return {id:id, speaker:name||last, text:b?b.innerText.replace(/\s+/g,' ').trim():''};
}).filter(function(r){return r.id&&r.text;}));})()"""


def is_connected() -> bool:
    return CONNECTED.exists()


class Tracker:
    """Turns repeated snapshots of the transcript into finished lines, each sent once.
    If Andrew switches on late, the last HISTORY blocks of the call so far are sent too."""

    HISTORY = 40

    def __init__(self):
        self.sent: Dict[str, str] = {}
        self.changed: Dict[str, tuple] = {}
        self.baseline = False

    def update(self, rows: List[Dict], now: float) -> List[tuple]:
        if not self.baseline and rows:
            for r in rows[:-self.HISTORY]:
                self.sent[r["id"]] = r["text"]
            self.baseline = True
        out = []
        for i, r in enumerate(rows):
            prev = self.changed.get(r["id"])
            if not prev or prev[0] != r["text"]:
                self.changed[r["id"]] = (r["text"], now)
            done = i < len(rows) - 1 or now - self.changed[r["id"]][1] >= STABLE_S
            old = self.sent.get(r["id"], "")
            if not done or r["text"] == old:
                continue
            fresh = r["text"][len(old):].strip() if r["text"].startswith(old) else r["text"]
            self.sent[r["id"]] = r["text"]
            if fresh:
                out.append((r["speaker"], fresh))
        return out


class OtterLink:
    def __init__(self, emit: Callable[[dict], None]):
        self.emit = emit
        self.win = None
        self.stop_flag = threading.Event()
        self.thread: Optional[threading.Thread] = None

    # -- one window, created on first use, hidden except for signing in ----------
    def _window(self, url: str, visible: bool):
        import webview
        if self.win is None:
            self.win = webview.create_window("Connect Otter - PBD Call Copilot", url, hidden=not visible,
                                             width=520, height=760)
            self.win.events.closing += self._closing
            time.sleep(1)
        else:
            self.win.load_url(url)
            (self.win.show if visible else self.win.hide)()
        return self.win

    def _closing(self):
        # Andrew closing the sign-in window only hides it: the hidden reader still needs it
        try:
            self.win.hide()
        except Exception:
            pass
        return False

    def _js(self, code: str):
        try:
            raw = self.win.evaluate_js(code)
            return json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return None

    def _url(self) -> str:
        try:
            return self.win.get_current_url() or ""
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
                CONNECTED.write_text("1")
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
    def start(self, on_line: Callable[[str, str], bool]) -> None:
        if not is_connected() or (self.thread and self.thread.is_alive()):
            return
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._run, args=(on_line,), name="otter", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_flag.set()

    def _run(self, on_line) -> None:
        t0, said_missing = time.time(), False
        try:
            self._window(BASE + "/home", visible=False)
            while not self.stop_flag.is_set():
                if self.stop_flag.wait(3):
                    break
                found = self._js(LIST_JS) or {}
                if found.get("signed_in") is False or "/signin" in self._url() or "/login" in self._url():
                    CONNECTED.unlink(missing_ok=True)
                    log.info("otter: signed out")
                    self.emit({"type": "otter", "connected": False, "message":
                               "Otter has signed you out, so the Copilot is transcribing the call itself. "
                               "Click Connect Otter to sign in again."})
                    return
                live = found.get("live") or []
                if not live:
                    if not said_missing and time.time() - t0 > NOT_FOUND_SAY_S:
                        said_missing = True
                        log.info("otter: no live conversation")
                        self.emit({"type": "otter", "connected": True, "message":
                                   "Otter isn't transcribing this call, so the Copilot is transcribing it itself."})
                    self.stop_flag.wait(SEARCH_EVERY_S)
                    continue
                conv = max(live, key=lambda s: s.get("start") or 0)
                log.info("otter: reading live conversation")
                self._read(conv["otid"], on_line)
                if not self.stop_flag.is_set():
                    self._window(BASE + "/home", visible=False)   # that conversation ended: look again
        except Exception:
            log.exception("otter reader stopped")
        finally:
            try:
                self.win.load_url("about:blank")
            except Exception:
                pass

    def _read(self, otid: str, on_line) -> None:
        self.win.load_url(f"{BASE}/u/{otid}?view=transcript")
        tracker, last_check = Tracker(), time.time()
        while not self.stop_flag.wait(1):
            rows = self._js(ROWS_JS)
            if isinstance(rows, list):
                for speaker, text in tracker.update(rows, time.time()):
                    on_line(speaker, text)
            if time.time() - last_check > 60:      # still live?
                last_check = time.time()
                if otid not in [s["otid"] for s in ((self._js(LIST_JS) or {}).get("live") or [])]:
                    return
