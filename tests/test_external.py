"""Checks the Otter link: lines posted by the browser extension reach the call.  python tests/test_external.py"""
import json
import sys
import threading
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import external  # noqa: E402

failed = 0


def check(name, ok):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


got = []
listening = {"on": True}
srv = external.make_server(lambda src, spk, text: got.append((src, spk, text)) or listening["on"], port=47699)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def post(body, header=True):
    req = urllib.request.Request("http://127.0.0.1:47699/line", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"X-PBD-Copilot": "1"} if header else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


code, d = post({"source": "Otter", "speaker": "Michael Wangler, M.D.", "text": "So are these tagged somehow"})
check("a line from the extension reaches the call", code == 200 and got[-1] == ("Otter", "Michael Wangler, M.D.", "So are these tagged somehow"))
check("the extension is told the Copilot is listening", d.get("listening") is True)
code, _ = post({"speaker": "x", "text": "y"}, header=False)
check("a request without the Copilot header (e.g. a web page) is refused", code == 403 and len(got) == 1)
listening["on"] = False
code, d = post({"speaker": "x", "text": "z"})
check("switched off: the extension is told so", d.get("listening") is False)
srv.shutdown()

# session side: Otter lines win over our own speech-to-text, which comes back if Otter stops
import time  # noqa: E402
import session as S  # noqa: E402
ev = []
cs = S.CallSession.__new__(S.CallSession)
cs.running, cs.started, cs.lines, cs.lock = True, time.time(), [], threading.Lock()
cs.events = ev.append
cs.diag = type("D", (), {"event": lambda *a, **k: None})()
cs.external_line("Otter", "Andrew Longenecker", "Hi Yoan")
cs.external_line("Otter", "Yoan ARRIBAT", "Well, we use trypsin")
cs._on_line({"speaker": "Them", "t": 1, "text": "well we use tripsin"})
check("Andrew's own lines are 'You', others keep their names",
      [(l["speaker"], l["name"]) for l in cs.lines] == [("Andrew", "Andrew Longenecker"), ("Yoan ARRIBAT", "Yoan ARRIBAT")])
check("our own speech-to-text steps back while Otter is supplying lines", len(cs.lines) == 2)
cs._on_line({"speaker": "Them", "t": 40, "text": "and now we are all back on our own"})
cs.external_at -= 31
cs.held = [(at - 31, line) for at, line in cs.held]
cs._use_held()
check("Otter quiet for 30 s: our own speech-to-text takes over again", cs.lines[-1]["text"] == "and now we are all back on our own"
      and {"type": "source", "source": ""} in ev)

print(f"\n{7 - failed}/7 checks passed")
sys.exit(1 if failed else 0)
