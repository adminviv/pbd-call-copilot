"""Read a transcript another app already shows (Otter's live page) instead of our own
speech-to-text. The "PBD Call Copilot - Otter" browser extension posts each new line here.

Listens on this computer only (127.0.0.1). Requests must carry the X-PBD-Copilot header:
a web page can't add that header to a request to us without our permission, so only the
extension (or a local test) can post lines.
"""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

log = logging.getLogger("copilot")

PORT = 47613
HEADER = "X-PBD-Copilot"


def make_server(on_line: Callable[[str, str, str], bool], port: int = PORT) -> ThreadingHTTPServer:
    """on_line(source, speaker, text) -> True if a call is being listened to."""

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            try:   # always read the body first: Windows aborts the connection if we reply before it
                n = min(int(self.headers.get("Content-Length", 0)), 20000)
                body = self.rfile.read(n)
            except (ValueError, OSError):
                return self._reply(400, {"ok": False})
            if self.path != "/line" or not self.headers.get(HEADER):
                return self._reply(403, {"ok": False})
            try:
                d = json.loads(body or b"{}")
                text = str(d.get("text", "")).strip()[:4000]
                speaker = str(d.get("speaker", "")).strip()[:80]
                source = str(d.get("source", "Otter"))[:20]
            except (ValueError, TypeError):
                return self._reply(400, {"ok": False})
            listening = bool(text) and on_line(source, speaker, text)
            self._reply(200, {"ok": True, "listening": listening})

        def do_GET(self):  # noqa: N802
            if self.path != "/status" or not self.headers.get(HEADER):
                return self._reply(403, {"ok": False})
            self._reply(200, {"ok": True, "app": "PBD Call Copilot"})

        def log_message(self, *a):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(on_line: Callable[[str, str, str], bool], port: int = PORT) -> Optional[ThreadingHTTPServer]:
    try:
        srv = make_server(on_line, port)
    except OSError:
        log.warning("transcript link: port %s busy (another copy of the app open?)", port)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("transcript link listening on 127.0.0.1:%s", port)
    return srv
