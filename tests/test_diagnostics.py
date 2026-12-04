"""Checks for live/diagnostics.py.  python tests/test_diagnostics.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import diagnostics  # noqa: E402

T = Path(tempfile.mkdtemp())
diagnostics.FOLDER = T
diagnostics.ISSUES = T / "issues.jsonl"
failed = 0


def check(name, ok):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


# A call like Andrew's: slow computer, audio skipped, model switched, nothing usable said
d = diagnostics.CallDiagnostics("1.0.99")
d.model("parakeet", 4.0)
for _ in range(10):
    d.segment("Them", 8.0, 9.5, empty=False)       # slower than real time
d.lag(31.0)
d.skip(31.0, 98.0)
d.model("whisper-tiny.en", 1.0)
for _ in range(50):
    d.level("Them", 0.05)
    d.level("Andrew", 0.001)                       # mic almost silent
d.round(12.0, 0, 0, plain=False)
d.round(11.0, 0, 1, plain=False)
d.event("warning", message="This computer is transcribing slowly, so 129 s of audio was skipped to stay live.")
s = d.save("20261205-090000")
p = " | ".join(s["problems"])
check("skipped audio reported", "skipped 129 s" in p)
check("slow speech-to-text reported", "faster than speech" in p)
check("model switch reported", "parakeet -> whisper-tiny.en" in p)
check("empty suggestion rounds reported", "2 of 2 suggestion rounds" in p)
check("silent microphone reported", "Andrew side almost silent" in p)
check("warnings shown on screen are kept", "129 s of audio" in p)
check("problem calls go to issues.jsonl", json.loads(diagnostics.ISSUES.read_text().splitlines()[0])["call"] == "20261205-090000")
check("machine details included", bool(s["machine"]["cores"]))

clean = diagnostics.CallDiagnostics("1.0.99")
clean.segment("Them", 8.0, 1.0, empty=False)
clean.level("Them", 0.05)
check("a good call has no problems", clean.summary()["problems"] == [])
print(f"\n{9 - failed}/9 checks passed")
sys.exit(1 if failed else 0)
