"""Checks how the Copilot reads Otter's live page: each finished line once, with names.  python tests/test_otter_live.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import otter_live  # noqa: E402

failed = 0


def check(name, ok):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


t = otter_live.Tracker()
row = lambda i, s, x: {"id": i, "speaker": s, "text": x}  # noqa: E731
out = t.update([row("a", "Andrew Longenecker", "Hi all.")], 0)
check("switching on mid-call: the call so far is picked up (newest block waits until finished)", out == [])
out = t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put")], 1)
check("an earlier block is finished once a new one starts", out == [("Andrew Longenecker", "Hi all.")])
out = t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put trypsin.")], 2)
check("the newest block isn't sent while it is still growing", out == [])
out = t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put trypsin.")], 5.5)
check("the newest block is sent after 3 s without change", out == [("Yoan ARRIBAT", "We put trypsin.")])
out = t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put trypsin. On cells.")], 6)
out += t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put trypsin. On cells.")], 9.5)
check("words added to a sent block: only the new words are sent", out == [("Yoan ARRIBAT", "On cells.")])
out = t.update([row("a", "Andrew Longenecker", "Hi all."), row("b", "Yoan ARRIBAT", "We put trypsin. On cells.")], 30)
check("nothing is sent twice", out == [])

t2 = otter_live.Tracker()
many = [row(str(i), "X", f"line {i}") for i in range(100)]
out = t2.update(many, 0)
check("a long call so far: only the last 40 blocks are picked up", len(out) == 39 and out[0][1] == "line 60")

print(f"\n{7 - failed}/7 checks passed")
sys.exit(1 if failed else 0)
