"""Windows-only experiment: run the shipped update hand-over exactly as the app does,
from a windowless child process (like the packaged app), and report what happened.

    python tests/debug_handover.py <Setup.exe> <installed app exe> <variant: exact|capture>
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

setup, exe, variant = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3]
root = Path(__file__).resolve().parent.parent
log = Path(tempfile.gettempdir()) / "pbd-copilot-update-install.log"
handover_out = Path(tempfile.gettempdir()) / "handover-output.txt"
for p in (log, handover_out):
    p.unlink(missing_ok=True)

child = f'''
import os, sys, subprocess
sys.path.insert(0, r"{root}"); sys.path.insert(0, r"{root / 'live'}")
import updater
sys.executable = r"{exe}"
if "{variant}" == "capture":
    real = subprocess.Popen
    def wrapped(args, **kw):
        return real(["cmd", "/c", '"' + args[2] + '" > "{handover_out}" 2>&1'], **kw)
    subprocess.Popen = wrapped
updater.install_and_restart(r"{setup}")
os._exit(0)
'''
pyw = Path(sys.executable).with_name("pythonw.exe")
t0 = time.time()
err = Path(tempfile.gettempdir()) / "fake-app-stderr.txt"
with open(err, "w") as ef:
    app = subprocess.Popen([str(pyw), "-c", child], stderr=ef)
    app.wait()
print(f"fake app exited after {time.time() - t0:.1f}s with code {app.returncode}")
print("--- fake app errors:\n" + (err.read_text(errors="replace") or "(none)"))
for _ in range(60):
    if log.exists() and "Installation process succeeded" in log.read_text(errors="replace"):
        break
    time.sleep(5)
time.sleep(10)
script = Path(tempfile.gettempdir()) / "pbd-copilot-update.cmd"
print("--- generated script:\n" + (script.read_text() if script.exists() else "(missing)"))
print("--- installer log exists:", log.exists())
if log.exists():
    print("\n".join(log.read_text(errors="replace").splitlines()[-8:]))
print("--- hand-over output:\n" + (handover_out.read_text(errors="replace") if handover_out.exists() else "(none)"))
out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq PBD Call Copilot.exe"], capture_output=True, text=True).stdout
print("--- app reopened:", "PBD Call Copilot.exe" in out)
subprocess.run(["taskkill", "/F", "/IM", "PBD Call Copilot.exe"], capture_output=True)
