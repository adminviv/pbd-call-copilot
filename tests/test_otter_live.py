"""Checks how the Copilot reads Otter's live page.  python tests/test_otter_live.py
Made-up text only."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
import otter_live  # noqa: E402
import session as S  # noqa: E402

done = failed = 0


def check(name, ok):
    global done, failed
    done += 1
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name)


RATE = otter_live.RATE


def page(words, since=-1):
    """words: [(speaker, word, seconds)] as the page script returns them"""
    return {"rows": 1, "timed": True, "words": [[s, w, int(t * RATE)] for s, w, t in words if int(t * RATE) > since]}


def said(n, start=0.0, spk="Maya", tag="w"):
    return [(spk, f"{tag}{i}", start + i * 0.4) for i in range(n)]


# -- reading words ---------------------------------------------------------------
t = otter_live.Tracker(start=1000)
talk = said(300)
got, now = [], 1000
for second in range(1, 126):            # one person talks for two minutes without a break
    now = 1000 + second
    got.append(t.update(page([w for w in talk if w[2] <= second], t.since), now))
early = sum(len(g) for g in got[:30])
flat = [w[1] for g in got for w in g]
check("a long turn arrives while it is being said, not when it ends", early > 40)
check("every word once, in order", flat == [w[1] for w in talk])
check("each word has the time it was said", all(abs(w[2] - (1000 + int(w[1][1:]) * 0.4)) < 0.01 for g in got for w in g))

# Otter corrects the block and gives it a new id (what re-sent 660 words on Dec 21)
fixed = [("Maya", "corrected" if i % 50 == 0 else w, s) for i, (_, w, s) in enumerate(talk)]
more = said(25, 200, tag="new")
out = t.update(page(fixed + more, t.since), 1212) + t.update(page(fixed + more, t.since), 1216)
check("a corrected, longer block: only the new words", [w[1] for w in out] == [w[1] for w in more])
check("nothing is sent twice", t.update(page(fixed + more, t.since), 1300) == [])

t = otter_live.Tracker(start=1000 - 900)        # start time wrong by 15 minutes
t.update(page(said(5, 10)), 1015); out = t.update(page(said(5, 10)), 1018)
check("a wrong start time is corrected: words just said come out as just now", 1010 < out[-1][2] <= 1018)

t = otter_live.Tracker()
plain = lambda n: {"rows": 1, "timed": False, "words": [["Maya", f"w{i}", None] for i in range(n)]}  # noqa: E731
first = t.update(plain(500), 0)
t.update(plain(505), 1); out = t.update(plain(505), 5)
check("a page without word times: no replay, new words still arrive", first == [] and [w[1] for w in out] == [f"w{i}" for i in range(500, 505)])


# -- the call: each moment from Otter or from us, never both ------------------------
def call(ago):
    cs = S.CallSession.__new__(S.CallSession)
    cs.running, cs.started, cs.lines, cs.lock, cs.processed = True, time.time() - ago, [], threading.Lock(), 0
    cs.seen, cs.events = [], lambda e: cs.seen.append(e)
    cs.diag = type("D", (), {"event": lambda *a, **k: None})()
    return cs


def own(t, text, spk="Them", dur=4.0):
    return {"speaker": spk, "t": t, "dur": dur, "text": text}


cs = call(1090)                                  # Otter attaches 18 minutes into the call
for k in range(0, 1080, 10):
    cs._on_line(own(k, f"own{k} a b c d e f g", dur=9))
whole = [("Maya", f"o{i}", cs.started - 100 + i) for i in range(1190)]    # Otter has it all, from before we switched on
cs.external_words("Otter", whole)
otter = [l for l in cs.lines if l.get("source")]
check("attaching mid-call doesn't replay what we already have", sum(len(l["text"].split()) for l in otter) < 15)
check("and leaves no gap", otter and 1078 < otter[0]["t"] < 1082)

cs = call(1200)                                  # we heard nothing until Otter attached
cs.external_words("Otter", [("Maya", f"w{i}" + ("." if i % 12 == 11 else ""), cs.started + i * 0.5) for i in range(2000)])
check("a catch-up is split into lines, each with its own time", len(cs.lines) > 30 and len({l["t"] for l in cs.lines}) == len(cs.lines)
      and abs(cs.lines[20]["t"] - int(cs.lines[20]["text"].split()[0].strip("w.")) * 0.5) < 0.01)
k = S._recent(cs.lines)
check("suggestions treat only the newest part as just said", sum(len(l["text"].split()) for l in cs.lines[k:]) <= S.MAX_NEW_WORDS and k > 0)

cs = call(100)
cs.external_words("Otter", [("Maya", "hello", cs.started + 50), ("Andrew Longenecker", "hi", cs.started + 60)])
cs._on_line(own(55, "hello again from our own ears"))
check("our own copy of what Otter has is dropped", len(cs.lines) == 2)
cs._on_line(own(48, "said before Otter took over", "Andrew", 1))
check("a line from before Otter took over is kept", cs.lines[-1]["t"] == 48)
cs._on_line(own(70, "Otter has not got this far yet but we have"))
check("ahead of Otter: held back, not shown", len(cs.lines) == 3)
cs.external_at -= 40; cs.held = [(a - 40, l) for a, l in cs.held]; cs._use_held()
check("Otter silent 30 s while people talk: our own words are used, none lost", cs.lines[-1]["t"] == 70 and {"type": "source", "source": ""} in cs.seen)
cs.external_words("Otter", [("Maya", "late", cs.started + 71), ("Maya", "fresh", cs.started + 90)])
check("Otter back: goes on from where we are", cs.lines[-1]["text"] == "fresh" and cs.using == "Otter")

# -- the saved file ----------------------------------------------------------------
import tempfile  # noqa: E402
S.TRANSCRIPTS = Path(tempfile.mkdtemp())
S.recordings.save = lambda r: None
cs.lines = [{"speaker": "Zoë", "t": 9, "text": "Yeah, yeah… “quoted” — café"}, {"speaker": "Them", "t": 3, "text": "first"}]
cs.meeting_info, cs.plain, cs.cards_shown, cs.starred = {}, [], [], []
cs.diag = type("D", (), {"save": lambda *a: {}, "event": lambda *a, **k: None})()
cs._save()
raw = next(S.TRANSCRIPTS.glob("*.txt")).read_bytes()
check("the saved file is UTF-8, in the order things were said", raw.decode("utf-8").splitlines()[1].endswith("“quoted” — café")
      and raw.startswith(b"[0:03] Them"))


# -- finding the call: failures never end it ----------------------------------------
class Link(otter_live.OtterLink):
    def __init__(self, lists):
        super().__init__(lambda e: self.told.append(e))
        self.told, self.lists, self.opened, self.win = [], lists, [], self

    def load_url(self, u): self.opened.append(u)
    def _window(self, url, visible): self.opened.append(url); return self
    def _drop_window(self): self.opened.append("new window")
    def _url(self): return otter_live.BASE + "/home"

    def _js(self, code):
        if "speeches" in code:
            r = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
            if isinstance(r, Exception):
                raise r
            return r
        since = int(code.rsplit("(", 1)[1].rstrip(")"))
        return page([("Maya", f"w{i}", i * 0.1) for i in range(int((time.time() - T0) * 10))], since)


T0 = time.time()
otter_live.is_connected = lambda: True
otter_live.SEARCH_EVERY_S, otter_live.CHECK_EVERY_S, otter_live.STABLE_S = 0.2, 1, 0.5
LIVE = {"signed_in": True, "live": [{"otid": "a", "start": T0, "sure": True}]}
NONE = {"signed_in": True, "live": [], "seen": []}
link, words, notes = Link([{"error": "x"}, NONE, otter_live.PageStuck("x"), LIVE, {"error": "x"}, NONE, NONE, NONE, NONE, LIVE]), [], []
otter_live.log.disabled = True
link.start(words.extend, note=lambda k, **i: notes.append(i["state"]))
time.sleep(12)
link.start(words.extend)                 # switched off and straight on again
first = [w[1] for w in words]
check("errors, 'no call' answers and a stuck page don't stop it: it attaches", len(first) > 20 and "new window" in link.opened)
check("failed live checks while words arrive: stays attached, nothing twice", first == [f"w{i}" for i in range(len(first))]
      and sum("/u/a" in u for u in link.opened) == 1)
check("why it isn't attached is recorded", "can't read the list" in notes and "no live conversation" in notes)
n = len(words); time.sleep(7)
check("off and straight on again: the new reader attaches", len(words) > n)
link.stop(); time.sleep(1.5); n = len(words); time.sleep(1.5)
check("off: nothing more is read", len(words) == n)

print(f"\n{done - failed}/{done} checks passed")
sys.exit(1 if failed else 0)
