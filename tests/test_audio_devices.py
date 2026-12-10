"""Checks for ActiveDevicePicker (Windows: several speaker devices).  python tests/test_audio_devices.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
from audio import ActiveDevicePicker  # noqa: E402

failed = 0


def check(name, ok):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


def feed(p, seconds, devices, t0=0.0):
    """devices: {name: rms}; returns how many blocks each device got through."""
    kept = {d: 0 for d in devices}
    for k in range(int(seconds * 2)):
        for d, rms in devices.items():
            kept[d] += p.keep(d, rms, t0 + k * 0.5)
    return kept


p = ActiveDevicePicker()
k = feed(p, 10, {"Headset": 0.05, "Speakers": 0.0, "HDMI": 0.0, "Zoom virtual": 0.0})
check("call device kept, idle devices dropped (Andrew's Dec 4 setup)",
      k["Headset"] >= 17 and k["Speakers"] + k["HDMI"] + k["Zoom virtual"] <= 2)
p2 = ActiveDevicePicker()
k = feed(p2, 10, {"Headset": 0.05, "Speakers": 0.05})
check("two devices carrying the same call: only one is used", min(k.values()) <= 1)
p3 = ActiveDevicePicker()
feed(p3, 5, {"Headset": 0.05, "Speakers": 0.0})
k = feed(p3, 10, {"Headset": 0.0, "Speakers": 0.06}, t0=5)
check("call moves to the speakers: picker follows", k["Speakers"] >= 12)
p4 = ActiveDevicePicker()
feed(p4, 5, {"Headset": 0.05, "Speakers": 0.0})
k = feed(p4, 5, {"Speakers": 0.001}, t0=8)           # headset unplugged: stops delivering
check("unplugged device: falls back to one still delivering", k["Speakers"] >= 9)
import random  # noqa: E402
random.seed(7)
p5 = ActiveDevicePicker()
for k in range(8 * 60 * 2):                          # 8 min of quiet hiss on 4 devices
    for d in ("Headset", "Speakers", "HDMI", "Zoom virtual"):
        p5.keep(d, random.uniform(0, 0.0008), k * 0.5)
check("quiet hiss on 4 devices does not make it jump around (Dec 7: 62 switches)", p5.switches <= 1)
p6 = ActiveDevicePicker()
for k in range(8 * 60 * 2):                          # speech on headset, short bursts elsewhere
    p6.keep("Headset", 0.04 if k % 6 else 0.0, k * 0.5)
    p6.keep("Speakers", 0.09 if k % 10 == 0 else 0.0, k * 0.5)
check("short sound blips on another device do not steal the call", p6.switches <= 2)
check("single source without a device name always kept", ActiveDevicePicker().keep("", 0.0, 0))
# Windows microphones soundcard refuses (AssertionError, e.g. Jabra Evolve Link) open via PortAudio
import types  # noqa: E402
import audio  # noqa: E402
fake_sd = types.SimpleNamespace(
    query_hostapis=lambda: [{"name": "MME"}, {"name": "Windows WASAPI"}],
    query_devices=lambda: [
        {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2},
        {"name": "Microphone (Jabra EVOLVE LINK)", "hostapi": 1, "max_input_channels": 1},
        {"name": "Microphone (Jabra EVOLVE LINK)", "hostapi": 0, "max_input_channels": 1},
        {"name": "Microphone Array (Realtek(R) Au", "hostapi": 0, "max_input_channels": 2},
        {"name": "Speakers (Jabra EVOLVE LINK)", "hostapi": 0, "max_input_channels": 0}])
sys.modules["sounddevice"] = fake_sd
check("Jabra found by name, MME preferred", audio._portaudio_index("Microphone (Jabra EVOLVE LINK)") == 2)
check("31-character MME name still matches",
      audio._portaudio_index("Microphone Array (Realtek(R) Audio)") == 3)


class Refusing:
    name, isloopback = "Microphone (Jabra EVOLVE LINK)", False
    def recorder(self, **kw):
        raise AssertionError()


opened = []
audio._PortAudioRecorder = lambda index, frames: opened.append(index) or "portaudio"
audio.sys.platform = "win32"
check("refused Windows microphone falls back to PortAudio", audio.open_recorder(Refusing(), 8000) == "portaudio" and opened == [2])
print(f"\n{10 - failed}/10 checks passed")
sys.exit(1 if failed else 0)
