"""What happened during a call, technically, so problems can be found and fixed.

Never the words of the call: only timings, levels, model choices, warnings and the
computer's specs. Each call's summary is saved with its recording, written to the log,
and, if anything went wrong, added to ~/.pbd-copilot/issues.jsonl. "Report a problem"
packs these (no transcripts) into one file the user can send.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("copilot")
FOLDER = Path.home() / ".pbd-copilot"
ISSUES = FOLDER / "issues.jsonl"

SLOW_RTF = 1.5          # transcribing less than 1.5x faster than speech = at risk of falling behind
EMPTY_ROUNDS_SHARE = 0.5


def _cpu_name() -> str:
    try:
        if sys.platform.startswith("win"):
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        if sys.platform == "darwin":
            return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
    except Exception:
        pass
    return platform.processor() or platform.machine()


def _ram_gb() -> Optional[float]:
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class MEM(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("ae", ctypes.c_ulonglong)]
            m = MEM(); m.len = ctypes.sizeof(MEM)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return round(m.total / 2 ** 30, 1)
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return round(int(out) / 2 ** 30, 1)
    except Exception:
        pass
    return None


def machine() -> Dict:
    return {"os": f"{platform.system()} {platform.release()} ({platform.version()[:40]})",
            "cpu": _cpu_name(), "cores": os.cpu_count(), "ram_gb": _ram_gb(), "arch": platform.machine()}


class CallDiagnostics:
    def __init__(self, app_version: str = ""):
        self.t0 = time.time()
        self.app_version = app_version
        self.events: List[Dict] = []          # timeline: model loads, switches, skips, warnings, errors
        self.segments: List[Dict] = []        # per transcribed piece: speaker, audio s, compute s, empty?
        self.levels: Dict[str, List[float]] = {}
        self.max_lag = 0.0
        self.skipped_s = 0.0
        self.rounds: List[Dict] = []          # suggestion rounds: seconds, cards, dropped, had plain words
        self.models: List[str] = []

    def at(self) -> float:
        return round(time.time() - self.t0, 1)

    def event(self, kind: str, **info) -> None:
        self.events.append({"t": self.at(), "kind": kind, **info})
        log.info("call event %s %s", kind, json.dumps(info))

    def model(self, name: str, load_s: Optional[float] = None) -> None:
        self.models.append(name)
        self.event("model", name=name, **({"load_s": round(load_s, 1)} if load_s is not None else {}))

    def segment(self, speaker: str, audio_s: float, compute_s: float, empty: bool) -> None:
        self.segments.append({"spk": speaker, "audio_s": round(audio_s, 2), "compute_s": round(compute_s, 2),
                              "empty": empty})

    def level(self, speaker: str, rms: float) -> None:
        self.levels.setdefault(speaker, []).append(rms)

    def lag(self, seconds: float) -> None:
        self.max_lag = max(self.max_lag, seconds)

    def skip(self, lag: float, dropped: float) -> None:
        self.skipped_s += lag + dropped
        self.event("skipped_audio", lag_s=round(lag, 1), dropped_s=round(dropped, 1))

    def round(self, seconds: float, cards: int, dropped: int, plain: bool) -> None:
        self.rounds.append({"t": self.at(), "s": round(seconds, 1), "cards": cards, "dropped": dropped, "plain": plain})

    # -- summary ------------------------------------------------------------
    def summary(self) -> Dict:
        audio = sum(s["audio_s"] for s in self.segments)
        compute = sum(s["compute_s"] for s in self.segments)
        per_spk = {}
        for spk, vals in self.levels.items():
            heard = [v for v in vals if v >= 0.006]
            per_spk[spk] = {"avg_level": round(sum(vals) / len(vals), 4) if vals else 0,
                            "share_heard": round(len(heard) / len(vals), 2) if vals else 0}
        rtf = round(audio / compute, 1) if compute else None
        empty_rounds = sum(1 for r in self.rounds if not r["plain"])
        problems = []
        if self.skipped_s:
            problems.append(f"skipped {round(self.skipped_s)} s of audio to stay live")
        if rtf is not None and rtf < SLOW_RTF:
            problems.append(f"speech-to-text only {rtf}x faster than speech (needs >= {SLOW_RTF}x)")
        if len(self.models) > 1:
            problems.append("switched speech model during the call: " + " -> ".join(self.models))
        if self.rounds and empty_rounds / len(self.rounds) >= EMPTY_ROUNDS_SHARE:
            problems.append(f"{empty_rounds} of {len(self.rounds)} suggestion rounds had no usable conversation")
        for spk, v in per_spk.items():
            if v["share_heard"] < 0.05:
                problems.append(f"{spk} side almost silent (heard {int(v['share_heard'] * 100)}% of the time)")
        problems += [f"{e['kind']}: {e.get('message', '')}" for e in self.events if e["kind"] in ("warning", "error")]
        return {
            "app_version": self.app_version, "machine": machine(), "minutes": round(self.at() / 60, 1),
            "models": self.models,
            "transcription": {"pieces": len(self.segments), "speech_s": round(audio), "compute_s": round(compute, 1),
                              "speed_x": rtf, "slowest_piece_s": max((s["compute_s"] for s in self.segments), default=0),
                              "empty_pieces": sum(1 for s in self.segments if s["empty"]),
                              "max_lag_s": round(self.max_lag, 1), "skipped_s": round(self.skipped_s)},
            "sound": per_spk,
            "suggestions": {"rounds": len(self.rounds), "cards": sum(r["cards"] for r in self.rounds),
                            "dropped": sum(r["dropped"] for r in self.rounds), "empty_rounds": empty_rounds,
                            "avg_round_s": round(sum(r["s"] for r in self.rounds) / len(self.rounds), 1) if self.rounds else 0},
            "events": self.events[-200:], "problems": problems,
        }

    def save(self, call_id: str = "") -> Dict:
        s = self.summary()
        log.info("call summary %s", json.dumps({k: v for k, v in s.items() if k != "events"}))
        if s["problems"]:
            FOLDER.mkdir(parents=True, exist_ok=True)
            with open(ISSUES, "a", encoding="utf-8") as f:
                f.write(json.dumps({"when": datetime.now().isoformat(timespec="seconds"), "call": call_id,
                                    "version": self.app_version, "problems": s["problems"],
                                    "machine": s["machine"], "transcription": s["transcription"],
                                    "sound": s["sound"], "models": s["models"]}) + "\n")
        return s


def export_report(recordings_folder: Path) -> Path:
    """One zip on the Desktop with the log, the issue list and each call's diagnostics.
    No transcripts, cards or notes: nothing that was said on a call."""
    desktop = Path.home() / "Desktop"
    target = (desktop if desktop.exists() else Path.home()) / f"PBD Call Copilot report {datetime.now():%Y-%m-%d %H%M}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("app.log", "app.log.1", "issues.jsonl"):
            if (FOLDER / name).exists():
                z.write(FOLDER / name, name)
        install_log = Path(tempfile.gettempdir()) / "pbd-copilot-update-install.log"
        if install_log.exists():   # how the last in-app update went (Windows installer log)
            z.write(install_log, "update-install.log")
        z.writestr("machine.json", json.dumps(machine(), indent=1))
        calls = []
        for p in sorted(recordings_folder.glob("*.json"), reverse=True)[:30]:
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            calls.append({"id": r.get("id"), "started": r.get("started"), "minutes": r.get("minutes"),
                          "diagnostics": r.get("diagnostics")})
        z.writestr("calls.json", json.dumps(calls, indent=1))
    return target
