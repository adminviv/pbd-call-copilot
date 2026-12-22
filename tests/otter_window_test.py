"""The Otter reader in a real hidden window (Edge on Windows, WebKit on Mac) against a stand-in
Otter that misbehaves like the real one: failed checks, a page that reloads itself, blocks that
are corrected, get new ids and grow for a long time, off and on again. Made-up words only.
  python tests/otter_window_test.py      (about a minute)"""
import json
import logging
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import webview  # noqa: E402
import otter_live  # noqa: E402
import session as S  # noqa: E402

PORT, T0 = 47688, time.time()
START = T0 - 600                 # the call has been going for 10 minutes
GAP = 0.4                        # one word every 0.4 s
counts = {"list": 0, "page": 0}

PAGE = """<!doctype html><body><div id=t></div><script>
async function tick(){ try{ const r=await fetch('/words'); const j=await r.json();
 document.getElementById('t').innerHTML=j.map(b=>'<div data-testid="transcript-bubble-row" id="'+b.id+'"><span data-testid="speaker-name">'+b.spk+'</span><div data-id="transcript-bubble" data-uuid="'+b.id+'">'+b.words.map(w=>'<span data-word="x" data-offset="'+w[1]+'">'+w[0]+' </span>').join('')+'</div></div>').join('');
 }catch(e){} setTimeout(tick,500);} tick();
setTimeout(()=>location.reload(), 9000);</script></body>"""


def blocks():
    n, out, size = int((time.time() - START) / GAP), [], 400     # 400 words = one turn of nearly 3 minutes
    for b in range(0, n, size):
        words = [[f"w{i}", int(i * GAP * otter_live.RATE)] for i in range(b, min(n, b + size))]
        if int(time.time()) % 7 < 3 and words:
            words[0][0] += "-corrected"
        out.append({"id": f"id{b}-{int(time.time()) // 5}", "spk": ["Maya Example", "Andrew Longenecker"][b // size % 2], "words": words})
    return out


class H(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        code, kind, body = 200, "application/json", "{}"
        if self.path.startswith("/forward/api/v1/speeches"):
            counts["list"] += 1
            if counts["list"] in (1, 4, 5):
                code = 500
            state = "RECORDING"          # what the first version didn't recognise: live_status stays "none"
            body = json.dumps({"speeches": [
                {"otid": "old", "live_status": "none", "speech_processing_state": "UNSPECIFIED", "process_finished": False, "start_time": T0 - 5000},
                {"otid": "now", "live_status": "none", "speech_processing_state": state, "process_finished": False, "has_started": True, "start_time": START}]})
        elif self.path.startswith("/forward/api/v1/speech"):
            body = json.dumps({"speech": {"live_status": "none", "speech_processing_state": "UNSPECIFIED", "transcripts": []}})
        elif self.path == "/words":
            body = json.dumps(blocks())
        elif self.path.startswith("/u/now"):
            counts["page"] += 1
            kind, body = "text/html", PAGE
        else:
            kind, body = "text/html", "<!doctype html><body>home</body>"
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def log_message(self, *a):
        pass


results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail else ""), flush=True)


def new_call():
    cs = S.CallSession.__new__(S.CallSession)
    cs.running, cs.started, cs.lines, cs.lock = True, time.time(), [], threading.Lock()
    cs.events = lambda e: None
    cs.diag = type("D", (), {"event": lambda *a, **k: None})()
    return cs


def judge(name, cs, ended):
    seq = [int(w.split("-")[0][1:]) for l in cs.lines for w in l["text"].split()]
    check(f"{name}: attached", len(seq) > 20, f"{len(seq)} words")
    if not seq:
        return
    check(f"{name}: every word once, in order, none missing", seq == list(range(seq[0], seq[0] + len(seq))),
          f"w{seq[0]}..w{seq[-1]}")
    check(f"{name}: nothing from before switching on", START + seq[0] * GAP >= cs.started - 0.5)
    check(f"{name}: right up to the end", ended - (START + seq[-1] * GAP) < 14, f"{ended - (START + seq[-1] * GAP):.1f} s behind")
    off = max(abs(cs.started + l["t"] - (START + int(l["text"].split()[0].split("-")[0][1:]) * GAP)) for l in cs.lines)
    check(f"{name}: lines carry the time they were said", off < 1.5, f"worst {off:.2f} s")


def drive():
    try:
        link = otter_live.OtterLink(lambda e: print("  told:", e.get("message"), flush=True))
        a = new_call()
        link.start(lambda w: a.external_words("Otter", w), note=lambda k, **i: print("  note:", i, flush=True))
        time.sleep(38)
        a.running = False
        judge("first call", a, time.time())
        b = new_call()                    # off and straight on again
        link.start(lambda w: b.external_words("Otter", w))
        time.sleep(24)
        b.running = False
        judge("off and on again", b, time.time())
        link.stop()
        # a script that never answers must not hang the reader
        otter_live.JS_TIMEOUT_S = 3
        time.sleep(3)
        real = link.win
        link.win = type("W", (), {"evaluate_js": lambda s, c: time.sleep(60)})()
        t = time.time()
        try:
            link._js("1")
            check("a page that never answers is given up on", False)
        except otter_live.PageStuck:
            check("a page that never answers is given up on", time.time() - t < 5)
        link.win = real
        link._drop_window()
        check("a stuck window can be replaced", link.win is None and link._window(f"{otter_live.BASE}/home", False) is not None)
        time.sleep(2)
        check("the fresh window works", (link._js(otter_live.LIST_JS).get("live") or [{}])[0].get("otid") == "now")
    except Exception as e:
        check(f"no error ({type(e).__name__}: {e})", False)
    print(f"pages opened: {counts['page']}, live checks: {counts['list']}")
    print(f"\n{sum(results)}/{len(results)} checks passed", flush=True)
    os._exit(0 if all(results) else 1)


logging.basicConfig(level=logging.WARNING)
otter_live.BASE = f"http://127.0.0.1:{PORT}"
otter_live.CHECK_EVERY_S = 5
otter_live.is_connected = lambda: True
otter_live.CONNECTED = Path(tempfile.mkdtemp()) / "connected"
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever, daemon=True).start()
threading.Timer(150, lambda: (print("FAIL  timed out", flush=True), os._exit(1))).start()
webview.create_window("test", html="<p>test</p>", width=300, height=200)
webview.start(drive, private_mode=False, storage_path=tempfile.mkdtemp())
