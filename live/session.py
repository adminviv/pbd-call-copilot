"""One call: audio -> transcript -> suggestions, all in background threads.

The UI only ever sees plain dicts through the `events` callback:
  {"type": "status",     ...}            listening / paused / model info
  {"type": "line",       speaker,t,text} a new transcript line
  {"type": "suggestions", topic, in_plain_words, cards}
  {"type": "error",      message}
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # engine lives one folder up

import copilot  # noqa: E402
import knowledge  # noqa: E402
import recordings  # noqa: E402
from diagnostics import CallDiagnostics  # noqa: E402
import numpy as np  # noqa: E402
import audio  # noqa: E402
from audio import ActiveDevicePicker, FileSource, MacMicSource, MacSystemSource, WindowsSource  # noqa: E402
from transcriber import MAX_BACKLOG_S, LiveTranscriber  # noqa: E402

SUGGEST_EVERY_S = 75      # how often a new stretch of conversation is analysed
MIN_NEW_WORDS = 60        # skip if little was said since last time
MIN_THEM_WORDS = 60       # no cards until the other side has actually said something (not just hellos)
MAX_CARDS = 2             # Andrew: "2 sounds good"
MAX_LAG_S = 20            # capture loop itself this far behind (rare now): skip ahead to the present
SLOW_BACKLOG_S = 60       # this much speech waiting to be transcribed: switch to the faster model (once).
                          # Cards come every 75 s, so a lag under a minute costs nothing (Andrew, Dec 13)
SILENT_WARN_S = 45        # warn if one side of the call has been silent this long
HEARD_RMS = 0.006         # same threshold the transcriber uses for "someone is speaking"
EXTERNAL_HOLD_S = 30      # Otter silent this long while we hear speech: use our own speech-to-text
MAX_NEW_WORDS = 600       # most words treated as "just said" in one suggestion round (75 s is ~200)
TRANSCRIPTS = Path.home() / "Documents" / "PBD Call Copilot" / "transcripts"


class CallSession:
    def __init__(self, events: Callable[[Dict], None], test_wav: Optional[str] = None,
                 offline: bool = False, meeting: str = "", meeting_info: Optional[Dict] = None,
                 app_version: str = ""):
        self._ui = events
        self.diag = CallDiagnostics(app_version)
        self.devices = audio.chosen() if not test_wav else {"mic": "", "speaker": ""}
        self.meeting = meeting   # calendar details of the call, if it's on the calendar (title, people, agenda)
        self.meeting_info = meeting_info or {}
        self.cards_shown: List[Dict] = []   # everything kept for Recordings
        self.plain: List[Dict] = []
        self.starred: List[str] = []
        self.test_wav = test_wav
        self.offline = offline   # self-test without Claude: audio + speech-to-text only
        self.lines: List[Dict] = []
        self.shown_asks: List[str] = []
        self.audio_q: "queue.Queue" = queue.Queue()
        self.sources = []
        self.running = False
        self.started = time.time()
        self.last_suggest_at = 0.0
        self.processed = 0  # transcript lines already analysed
        self.lock = threading.Lock()

    def events(self, event: Dict) -> None:
        """Everything for the screen goes through here, so warnings and errors are also
        kept in the call's diagnostics."""
        if event.get("type") in ("warning", "error"):
            self.diag.event(event["type"], message=event.get("message", ""))
        self._ui(event)

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self.started = time.time()
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            self.running = False
            self.lines += [{k: v for k, v in l.items() if k != "dur"} for _, l in getattr(self, "held", [])]
            self.held = []
            if getattr(self, "tr", None):
                self.tr.stop()
            for s in self.sources:
                s.stop()
            self.sources = []
        try:
            self._save()
        except Exception as e:   # a full disk must never stop the switch from turning off
            self.events({"type": "warning", "message": f"Couldn't save this call: {type(e).__name__}"})
        self.events({"type": "status", "state": "off"})

    def quiet_for(self) -> float:
        """Seconds since anyone (either side) was last heard."""
        heard = getattr(self, "last_heard", None)
        return time.time() - max(heard.values()) if heard else 0.0

    def star(self, ask: str) -> None:
        if ask in self.starred:
            self.starred.remove(ask)
        else:
            self.starred.append(ask)

    def _check_mac_permission(self) -> None:
        """The other side of the call needs macOS's screen & audio recording permission."""
        time.sleep(5)
        sources = self.sources
        if self.running and len(sources) > 1 and not sources[1].is_alive():
            self.events({"type": "error", "message":
                         "Can't hear the other side of the call. Open System Settings > Privacy & Security > "
                         "Screen & System Audio Recording, turn on PBD Call Copilot, then quit and reopen the app."})

    # -- workers ---------------------------------------------------------
    def _run(self) -> None:
        try:
            self.events({"type": "status", "state": "loading"})
            problem = "" if self.offline else self._self_check()
            if problem:   # say exactly what's wrong instead of "Listening" to nothing
                self.events({"type": "error", "message": problem})
                self.stop()
                return
            tr = LiveTranscriber(self._on_line, diag=self.diag)
            self.tr = tr
            tr.start()
            with self.lock:
                # Switched off while the speech model was loading: never start the microphone.
                if not self.running:
                    return
                if self.test_wav:
                    self.sources = [FileSource("Them", self.audio_q, self.started, self.test_wav)]
                elif sys.platform == "darwin":
                    self.sources = [
                        MacMicSource("Andrew", self.audio_q, self.started, self.devices["mic"]),
                        MacSystemSource("Them", self.audio_q, self.started),
                    ]
                else:
                    self.sources = [
                        WindowsSource("Andrew", self.audio_q, self.started, loopback=False,
                                      device_id=self.devices["mic"]),
                        WindowsSource("Them", self.audio_q, self.started, loopback=True,
                                      device_id=self.devices["speaker"]),
                    ]
                for s in self.sources:
                    s.start()
            self.events({"type": "status", "state": "listening", "model": tr.model_name})
            if sys.platform == "darwin" and not self.test_wav:
                threading.Thread(target=self._check_mac_permission, daemon=True).start()
            if not self.offline:
                threading.Thread(target=self._suggest_loop, daemon=True).start()
                threading.Thread(target=self._check_papers, daemon=True).start()
            self.last_heard = {s.speaker: time.time() for s in self.sources}
            self._log_devices()
            picker, device_now = ActiveDevicePicker(), ""
            warned = ""
            while self.running:
                try:
                    chunk = self.audio_q.get(timeout=0.5)
                    lag = time.time() - self.started - chunk.t
                    self.diag.lag(lag)
                    behind = tr.backlog_s
                    if behind > SLOW_BACKLOG_S and tr.use_faster_model():
                        self.diag.event("slow", lag_s=round(behind, 1), action="switched to the faster model")
                        self.events({"type": "status", "state": "listening", "model": tr.model_name})
                        self.events({"type": "warning", "message": "Transcription was falling behind, so the "
                                     "Copilot switched to its lighter speech model to stay live."})
                    if lag > MAX_LAG_S and not self.test_wav:
                        skipped = self._skip_to_now()
                        self.diag.skip(lag, skipped)
                        self.events({"type": "warning", "message":
                                     f"This computer is transcribing slowly, so {round(lag + skipped)} s of audio "
                                     "was skipped to stay live."})
                        continue
                    rms = float(np.sqrt(np.mean(chunk.samples ** 2))) if len(chunk.samples) else 0.0
                    if chunk.speaker == "Them" and not picker.keep(chunk.device, rms, time.time()):
                        continue   # another speaker device is the one carrying the call
                    if chunk.device and chunk.speaker == "Them" and chunk.device != device_now:
                        device_now = chunk.device
                        self.diag.event("call_audio_device", name=device_now)
                    self.diag.level(chunk.speaker, rms)
                    self.events({"type": "level", "speaker": chunk.speaker, "level": min(1.0, (rms / 0.12) ** 0.5)})
                    if rms >= HEARD_RMS:
                        self.last_heard[chunk.speaker] = time.time()
                    warned = self._check_hearing(warned)
                    tr.feed(chunk)
                    if tr.backlog_s > MAX_BACKLOG_S and not self.test_wav:
                        dropped = tr.drop_oldest()
                        if dropped:
                            self.diag.skip(tr.backlog_s, dropped)
                            self.events({"type": "warning", "message":
                                         f"This computer is transcribing slowly, so {round(dropped)} s of older audio "
                                         "was skipped to catch up."})
                except queue.Empty:
                    if self.test_wav and not any(s.is_alive() for s in self.sources):
                        tr.flush_all()
                        tr.wait_idle()
                        if not self.offline:
                            self._suggest_now(force=True)
                        self.stop()
                        return
            # Switched off: drop any half-finished sentence rather than transcribe it.
        except Exception as e:  # surface, don't crash the window
            self.events({"type": "error", "message": f"{type(e).__name__}: {e}"})
            self.running = False

    def _log_devices(self) -> None:
        """Which microphone and speakers this computer offers (names only), for diagnosing
        'nothing from my microphone' and similar problems."""
        if self.test_wav:
            return
        try:
            import soundcard as sc
            mic, fell_back = audio.find_microphone(self.devices["mic"])
            if fell_back:
                self.events({"type": "warning", "message": "The microphone chosen in Sound settings isn't connected, "
                             f"so the Copilot is using {mic.name}. Plug it in, or pick another in Sound settings."})
            self.diag.event("devices", using_microphone=str(mic.name), chosen=self.devices,
                            microphone=str(sc.default_microphone().name),
                            microphones=[str(m.name) for m in sc.all_microphones()][:8],
                            speakers=[str(x.name) for x in sc.all_speakers()][:8])
        except Exception as e:
            self.diag.event("devices", error=type(e).__name__)

    def _self_check(self) -> str:
        """Before listening: can we reach Claude with this key? Returns a problem or ''."""
        try:
            copilot.get_client().models.list(limit=1)
            return ""
        except Exception as e:
            name = type(e).__name__
            if name in ("AuthenticationError", "PermissionDeniedError"):
                return ("The PBD key on this computer was not accepted, so no suggestions can be made. "
                        "Ask Genevieve for the current key.")
            if name in ("APIConnectionError", "APITimeoutError"):
                return "No internet connection. Suggestions need internet; check Wi-Fi and switch on again."
            return f"Can't reach Claude right now ({name}). Try switching on again in a minute."

    def _check_papers(self) -> None:
        """Warn (don't stop) if no paper source works: cards would have no paper links."""
        if (knowledge.PEROXIOS_DB.exists() or knowledge.search_europepmc(["peroxisome"], limit=1)
                or knowledge.search_pubmed(["peroxisome"], limit=1)):
            return
        self.events({"type": "warning", "message":
                     "Can't reach the paper search, so suggestions may come without paper links."})

    def _check_hearing(self, warned: str) -> str:
        """Tell Andrew if one side of the call is silent, so 'Listening' is never misleading."""
        if self.test_wav:
            return warned
        now = time.time()
        quiet = [spk for spk, t in self.last_heard.items() if now - t > SILENT_WARN_S]
        if quiet == ["Them"]:
            msg = ("Not hearing the other side of the call. Is the call's sound playing on this computer "
                   "(not on your phone)?")
        elif quiet == ["Andrew"]:
            msg = "Not hearing your microphone. Check the microphone in your computer's sound settings."
        elif quiet:
            msg = "Not hearing anything yet. Is the call running on this computer?"
        else:
            msg = ""
        if msg != warned:
            self.events({"type": "warning", "message": msg} if msg else {"type": "ok"})
        return msg

    def _skip_to_now(self) -> float:
        """Drop queued audio so the panel stays live instead of building a backlog."""
        dropped = 0.0
        while True:
            try:
                dropped += len(self.audio_q.get_nowait().samples) / 16000
            except queue.Empty:
                return dropped

    # -- Otter's transcript, and our own speech-to-text as the standby ---------
    # Each moment of the call comes from one of the two, never both. While Otter supplies words
    # our own lines are held back; words Otter covers are dropped, and if Otter goes silent for
    # EXTERNAL_HOLD_S while we still hear speech, the held lines are used, so nothing is lost.
    external_at = 0.0         # clock time of Otter's last words (0: never)
    external_from = 0.0       # Otter took over here (seconds into the call)
    external_until = 0.0      # Otter covers the call up to here (seconds into the call)
    own_until = 0.0           # our own speech-to-text covers the call up to here
    using = ""                # "Otter" while its words are being used

    def external_line(self, source: str, speaker: str, text: str) -> bool:
        """A line without a time (the older browser extension): it was said just now."""
        now = time.time()
        return self.external_words(source, [(speaker, w, None) for w in text.split()], now)

    def external_words(self, source: str, words: List, now: Optional[float] = None) -> bool:
        """New words from a transcript another app shows: [(speaker, word, clock time or None)].
        Only words said since switching on, and not already transcribed here, are used."""
        if not self.running:
            return False
        now = now or time.time()
        lines: List[Dict] = []
        for speaker, word, at in words:
            t = now - self.started if at is None else min(at, now) - self.started
            if t < 0 or (at is not None and t <= self.own_until):
                continue
            low = speaker.lower()
            who = "Andrew" if ("longenecker" in low or low in ("andrew", "you")) else (speaker or "Them")
            last = lines[-1] if lines else None
            full = last and len(last["words"]) >= 40 and last["words"][-1][-1] in ".?!"
            if not last or last["speaker"] != who or full or t - last["end"] > 20:
                last = {"speaker": who, "name": speaker, "t": t, "end": t, "words": [], "source": source}
                lines.append(last)
            last["words"].append(word)
            last["end"] = max(last["end"], t)
        with self.lock:
            self.external_at = now
            if lines and self.using != source:
                self.external_from = lines[0]["t"]
            if lines:
                self.external_until = max([self.external_until] + [l["end"] for l in lines])
            self.held = [h for h in getattr(self, "held", []) if not self._covered(h[1])]
        if lines and self.using != source:
            self.using = source
            self.diag.event("transcript_source", source=source)
            self.events({"type": "source", "source": source})
        for l in lines:
            self._add({"speaker": l["speaker"], "name": l["name"], "t": l["t"],
                       "text": " ".join(l["words"]), "source": source})
        return True

    def _on_line(self, line: Dict) -> None:
        """A line from our own speech-to-text."""
        if not self.running:   # finished transcribing after Andrew switched off: discard
            return
        if self.using and line["t"] >= self.external_from:   # (earlier: said before Otter took over)
            with self.lock:
                if not self._covered(line):      # Otter hasn't got this far yet: keep it ready
                    self.held = getattr(self, "held", []) + [(time.time(), line)]
            self._use_held()
            return
        self._add_own(line)

    def _covered(self, line: Dict) -> bool:
        return line["t"] < self.external_until + 1.5    # the two clocks agree to about a second

    def _add_own(self, line: Dict) -> None:
        self.own_until = max(self.own_until, line["t"] + line.get("dur", 0.0))
        self._add({k: v for k, v in line.items() if k != "dur"})

    def _use_held(self) -> None:
        """Otter silent for a while although we hear speech: go back to our own lines."""
        now = time.time()
        with self.lock:
            held = getattr(self, "held", [])
            if not held or now - max(self.external_at, held[0][0]) <= EXTERNAL_HOLD_S:
                return
            if sum(len(l["text"].split()) for _, l in held) < 8:    # a cough or "mm-hm", not a stopped Otter
                return
            self.held, self.using = [], ""
        self.diag.event("transcript_source", source="own")
        self.events({"type": "source", "source": ""})
        for _, line in held:
            self._add_own(line)

    def _add(self, line: Dict) -> None:
        with self.lock:
            self.lines.append(line)
        self.events({"type": "line", **line})

    def _suggest_loop(self) -> None:
        while self.running:
            time.sleep(5)
            self._use_held()
            if time.time() - self.last_suggest_at >= SUGGEST_EVERY_S:
                self._suggest_now()

    def _suggest_now(self, force: bool = False) -> None:
        with self.lock:
            new = self.lines[self.processed:]
            at = _recent(new)      # a burst of catch-up is background, not "what was just said"
            history, taken = self.lines[:self.processed] + new[:at], len(new)
            new = new[at:]
        words = sum(len(l["text"].split()) for l in new)
        them = sum(len(l["text"].split()) for l in self.lines if l["speaker"] != "Andrew")
        if not force and (words < MIN_NEW_WORDS or them < MIN_THEM_WORDS):
            return
        self.last_suggest_at = time.time()
        if not new:
            return
        self.processed += taken
        t0 = time.time()
        try:
            res = copilot.suggest(_render(new), _render(history), self.shown_asks, meeting=self.meeting)
        except Exception as e:
            self.events({"type": "error", "message": f"Suggestion step failed: {type(e).__name__}"})
            return
        self.diag.round(time.time() - t0, len(res.get("cards", [])), len(res.get("dropped", [])),
                        bool(res.get("in_plain_words")))
        if not self.running:   # Andrew switched off while Claude was thinking: show nothing
            return
        cards = res.get("cards", [])[:MAX_CARDS]
        self.shown_asks += [c["ask"] for c in cards]
        at = _clock(new[-1]["t"])
        self.cards_shown += [{**c, "at": at} for c in cards]
        if res.get("topic") or res.get("in_plain_words"):
            self.plain.append({"at": at, "topic": res.get("topic") or "", "text": res.get("in_plain_words", "")})
        self.events({"type": "suggestions", "topic": res.get("topic"),
                     "in_plain_words": res.get("in_plain_words", ""), "cards": cards,
                     "at": _clock(new[-1]["t"])})

    def _save(self) -> None:
        started = datetime.fromtimestamp(self.started)
        call_id = f"{started:%Y%m%d-%H%M%S}"
        diag = self.diag.save(call_id if self.lines else "")   # always kept, even if nothing was heard
        if not self.lines:
            return
        self.lines.sort(key=lambda l: l["t"])     # in the order things were said
        TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
        path = TRANSCRIPTS / f"{datetime.now():%Y-%m-%d_%H%M}_call.txt"
        path.write_text(_render(self.lines), encoding="utf-8")
        recordings.save({
            "id": call_id, "title": self.meeting_info.get("title") or "Call",
            "attendees": self.meeting_info.get("attendees", []), "started": started.isoformat(timespec="seconds"),
            "minutes": max(1, round((time.time() - self.started) / 60)),
            "topic": self.plain[-1]["topic"] if self.plain else "",
            "lines": self.lines, "plain": self.plain, "cards": self.cards_shown, "starred": self.starred,
            "diagnostics": diag,
        })
        self.events({"type": "status", "state": "saved", "path": str(path), "recording": call_id})


def _recent(lines: List[Dict]) -> int:
    """Index of the first line to treat as just said: the newest MAX_NEW_WORDS."""
    words, i = 0, len(lines)
    while i and (words == 0 or words + len(lines[i - 1]["text"].split()) <= MAX_NEW_WORDS):
        i -= 1
        words += len(lines[i]["text"].split())
    return i


def _clock(t: float) -> str:
    t = int(t)
    return f"{t // 60}:{t % 60:02d}"


def _render(lines: List[Dict]) -> str:
    return "\n".join(f"[{_clock(l['t'])}] {l['speaker']}: {l['text']}" for l in lines)
