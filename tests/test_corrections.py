"""Checks for live/corrections.py.  python tests/test_corrections.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "live"))
from corrections import fix  # noqa: E402

CASES = [
    ("very specific bio chemistry peroxy some raw stuff", "very specific bio chemistry peroxisome raw stuff"),
    ("the paroxysms were empty", "the peroxisomes were empty"),
    ("paroxysomal disorders", "peroxisomal disorders"),
    ("paroxysmal disorder", "peroxisomal disorder"),
    ("she had paroxysmal seizures", "she had paroxysmal seizures"),   # a real medical word: leave it
    ("we loaded it into Proxy OS", "we loaded it into PeroxiOS"),
    ("pex 10 and Pex5", "PEX10 and PEX5"),
    ("To PEX-5 binds cargo, then pecs 5 gets stuck", "To PEX5 binds cargo, then PEX5 gets stuck"),
    # Andrew, Dec 13: never invent a gene nobody said
    ("the pecs one, the pecs six", "the pecs one, the pecs six"),
    ("or pex9 able to keep this expertise", "or pex9 able to keep this expertise"),
    ("PEC. 5 gets stuck", "PEC. 5 gets stuck"),
    ("how peroxysms import", "how peroxisomes import"),
    ("plasmallogen levels drop", "plasmalogen levels drop"),
    ("Which isn't AAA at pace", "Which isn't AAA ATPase"),
    ("zell weger spectrum", "Zellweger spectrum"),
    ("the PVD Project", "the PBD Project"),
    ("I'm Andrew Lonnecker", "I'm Andrew Longenecker"),
    ("a proxy for the outcome", "a proxy for the outcome"),          # ordinary words stay
    ("PEX2, PEX2, PEX2, PEX2, PEX2, PEX2, PEX2, PEX2, P", "PEX2, PEX2… P"),   # Andrew's Dec 4 loops
    ("All right, all right, all right, all right, all right", "All right, all right…"),
    ("PEX1, PEX2, PEX2, PEX2, PEX2", "PEX1, PEX2, PEX2…"),
    ("that that is fine", "that that is fine"),                   # a normal double stays
]
failed = 0
for heard, want in CASES:
    got = fix(heard)
    ok = got == want
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + f"{heard!r} -> {got!r}" + ("" if ok else f" (wanted {want!r})"))
print(f"\n{len(CASES) - failed}/{len(CASES)} checks passed")
sys.exit(1 if failed else 0)
