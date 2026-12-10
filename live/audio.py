"""Call audio in, 16 kHz mono chunks out.

Two sources, kept separate so the transcript knows who spoke:
  - "Andrew": the microphone
  - "Them":   everything the computer is playing (the other people on the Zoom call),
              captured with Windows' built-in loopback, or on a Mac with Apple's
              ScreenCaptureKit (mac/syscap.swift) - nothing joins the call.

FileSource replays a .wav as if it were live, for testing on any machine.
"""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict

import numpy as np
from pathlib import Path

RATE = 16000          # what Whisper expects
BLOCK_SECONDS = 0.5   # how often each source hands over audio


@dataclass
class Chunk:
    speaker: str
    samples: np.ndarray  # float32 mono at RATE
    t: float             # seconds since the session started
    device: str = ""     # which sound device it came from (Windows loopback can have several)


class ActiveDevicePicker:
    """Windows can deliver the other side of the call from several speaker devices at once
    (laptop speakers, headset, HDMI, Zoom's virtual device), some carrying the call and some
    only silence. Mixing them into one stream chops the speech into 1-2 word fragments and
    multiplies the work (Andrew's calls on Dec 4). This keeps only the device that is
    actually carrying the sound, and switches when the call moves to another device."""

    WINDOW = 6          # blocks (3 s) of loudness compared
    SWITCH = 2.0        # another device must be this much louder to take over
    STALE_S = 2.0       # a device that stopped delivering is dropped

    def __init__(self):
        self.recent: Dict[str, Deque[float]] = {}
        self.seen: Dict[str, float] = {}
        self.current = ""

    def keep(self, device: str, rms: float, now: float) -> bool:
        if not device:
            return True
        self.recent.setdefault(device, deque(maxlen=self.WINDOW)).append(rms)
        self.seen[device] = now
        live = {d: sum(q) / len(q) for d, q in self.recent.items() if now - self.seen[d] <= self.STALE_S}
        if self.current not in live:
            self.current = max(live, key=live.get)
        best = max(live, key=live.get)
        if best != self.current and live[best] > self.SWITCH * live[self.current] + 1e-4:
            self.current = best
        return device == self.current


# -- which microphone and speakers to use (chosen in the app's Sound settings) -----
SETTINGS = Path.home() / ".pbd-copilot" / "devices.json"


def chosen() -> Dict[str, str]:
    """{"mic": id, "speaker": id}; "" means automatic (the system default microphone /
    whichever speaker device is carrying the call)."""
    try:
        import json
        d = json.loads(SETTINGS.read_text(encoding="utf-8"))
        return {"mic": str(d.get("mic", "")), "speaker": str(d.get("speaker", ""))}
    except (OSError, ValueError):
        return {"mic": "", "speaker": ""}


def choose(mic: str, speaker: str) -> Dict[str, str]:
    import json
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps({"mic": mic or "", "speaker": speaker or ""}), encoding="utf-8")
    return chosen()


def list_devices() -> Dict:
    """The microphones and speakers this computer offers, for the Sound settings screen."""
    import soundcard as sc
    try:
        default_mic = str(sc.default_microphone().id)
    except Exception:
        default_mic = ""
    try:
        default_spk = str(sc.default_speaker().id)
    except Exception:
        default_spk = ""
    mics = [{"id": str(m.id), "name": str(m.name), "default": str(m.id) == default_mic}
            for m in sc.all_microphones(include_loopback=False)]
    spks = [{"id": str(x.id), "name": str(x.name), "default": str(x.id) == default_spk} for x in sc.all_speakers()]
    return {"microphones": mics, "speakers": spks, "chosen": chosen()}


def find_microphone(mic_id: str):
    """The chosen microphone if it is connected, else the system default (and whether it fell back)."""
    import soundcard as sc
    if mic_id:
        for m in sc.all_microphones(include_loopback=False):
            if str(m.id) == mic_id:
                return m, False
    return sc.default_microphone(), bool(mic_id)


def open_recorder(device, frames: int):
    """Mac audio only accepts small block sizes on some devices (e.g. an iPhone or headset
    microphone); fall back to the device's own block size there."""
    try:
        return device.recorder(samplerate=RATE, channels=1, blocksize=frames)
    except TypeError:
        return device.recorder(samplerate=RATE, channels=1)


def test_level(mic_id: str, seconds: float = 2.0) -> Dict:
    """Record a couple of seconds from a microphone so the user can see it hears them."""
    mic, fell_back = find_microphone(mic_id)
    frames = int(RATE * seconds)
    with open_recorder(mic, int(RATE * BLOCK_SECONDS)) as rec:
        data = rec.record(numframes=frames)
    mono = data.mean(axis=1) if data.ndim > 1 else data
    rms = float(np.sqrt(np.mean(mono ** 2))) if len(mono) else 0.0
    peak = float(np.max(np.abs(mono))) if len(mono) else 0.0
    return {"name": str(mic.name), "level": min(1.0, (rms / 0.12) ** 0.5), "peak": peak,
            "heard": rms >= 0.006, "fell_back": fell_back}


class _Source(threading.Thread):
    def __init__(self, speaker: str, out: "queue.Queue[Chunk]", t0: float):
        super().__init__(daemon=True)
        self.speaker, self.out, self.t0 = speaker, out, t0
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()


class WindowsSource(_Source):
    """Microphone or speaker loopback through the `soundcard` package (WASAPI)."""

    def __init__(self, speaker: str, out, t0: float, loopback: bool, device_id: str = ""):
        super().__init__(speaker, out, t0)
        self.loopback = loopback
        self.device_id = device_id   # chosen in Sound settings; "" = automatic

    def run(self) -> None:
        import soundcard as sc  # Windows/WASAPI; imported here so tests run anywhere

        if not self.loopback:
            self._record(find_microphone(self.device_id)[0])
            return
        if self.device_id:   # one speaker/headset chosen in Sound settings: listen to it only
            try:
                self._record(sc.get_microphone(id=self.device_id, include_loopback=True))
                return
            except Exception:
                pass   # not connected any more: fall back to following the call automatically
        # The other side of the call: listen on EVERY speaker/headset, not just the
        # default one. The most common "only hears one side" cause in similar apps is
        # Zoom playing through a headset that isn't the Windows default. WASAPI
        # loopback only delivers audio from a device that is actually playing, so
        # idle devices add nothing.
        threads = []
        for spk in sc.all_speakers():
            try:
                dev = sc.get_microphone(id=str(spk.id), include_loopback=True)
            except Exception:
                continue
            t = threading.Thread(target=self._record, args=(dev,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    def _record(self, device) -> None:
        frames = int(RATE * BLOCK_SECONDS)
        name = str(getattr(device, "name", "") or "")
        try:
            with open_recorder(device, frames) as rec:
                while not self.stop_event.is_set():
                    data = rec.record(numframes=frames)
                    mono = data.mean(axis=1) if data.ndim > 1 else data
                    self.out.put(Chunk(self.speaker, mono.astype(np.float32), time.time() - self.t0, name))
        except Exception:
            if not self.loopback:
                raise   # no microphone at all: let the session report it
            # a headset was unplugged mid-call: the other devices keep listening


class MacMicSource(_Source):
    """The Mac's microphone through `soundcard` (CoreAudio)."""

    def __init__(self, speaker: str, out, t0: float, device_id: str = ""):
        super().__init__(speaker, out, t0)
        self.device_id = device_id

    def run(self) -> None:
        frames = int(RATE * BLOCK_SECONDS)
        with open_recorder(find_microphone(self.device_id)[0], frames) as rec:
            while not self.stop_event.is_set():
                data = rec.record(numframes=frames)
                mono = data.mean(axis=1) if data.ndim > 1 else data
                self.out.put(Chunk(self.speaker, mono.astype(np.float32), time.time() - self.t0))


def _syscap_path() -> Path:
    """The pbd-syscap helper: inside the packaged app, or built next to the source."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return root / "mac" / "pbd-syscap"


class MacSystemSource(_Source):
    """What the Mac is playing, via the pbd-syscap helper (16 kHz mono float32 on stdout)."""

    def run(self) -> None:
        proc = subprocess.Popen([str(_syscap_path())], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        block = int(RATE * BLOCK_SECONDS) * 4
        try:
            while not self.stop_event.is_set():
                raw = proc.stdout.read(block)
                if not raw:   # helper stopped (e.g. permission not granted yet)
                    return
                samples = np.frombuffer(raw[: len(raw) // 4 * 4], dtype=np.float32)
                self.out.put(Chunk(self.speaker, samples.copy(), time.time() - self.t0))
        finally:
            proc.kill()


class FileSource(_Source):
    """Plays a 16-bit mono/stereo .wav into the pipeline at real speed (speed=1)."""

    def __init__(self, speaker: str, out, t0: float, path: str, speed: float = 1.0):
        super().__init__(speaker, out, t0)
        self.path, self.speed = path, speed

    def run(self) -> None:
        with wave.open(self.path) as w:
            rate, channels = w.getframerate(), w.getnchannels()
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        if rate != RATE:
            idx = np.arange(0, len(audio), rate / RATE)
            audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
        step = int(RATE * BLOCK_SECONDS)
        for i in range(0, len(audio), step):
            if self.stop_event.is_set():
                return
            self.out.put(Chunk(self.speaker, audio[i:i + step], time.time() - self.t0))
            time.sleep(BLOCK_SECONDS / self.speed)
