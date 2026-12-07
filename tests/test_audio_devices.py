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
check("single source without a device name always kept", ActiveDevicePicker().keep("", 0.0, 0))
print(f"\n{5 - failed}/5 checks passed")
sys.exit(1 if failed else 0)
