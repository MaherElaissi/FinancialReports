"""Local web server for the dashboard, so its "Check connections" button can run the check.

`python -m e2v.pipeline dashboard` starts it on http://127.0.0.1:<port>/ (this computer only)
and opens the browser. It serves the dashboard (rebuilt on each load) and data/logs/, nothing
else from data/. POST /api/check runs the same checks as `python -m e2v.pipeline check`.
"""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import check, dashboard

log = logging.getLogger(__name__)
CHECK_HEADER = "X-E2V-Check"  # a custom header: other websites can't send it to localhost
                              # without a CORS preflight, which this server never answers


def make_handler(cfg):
    lock = threading.Lock()  # one check at a time

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet: one debug line per request
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = unquote(urlparse(self.path).path)
            if path in ("/", "/dashboard.html"):
                page = dashboard.write(cfg)
                if page:
                    return self._send(200, page.read_bytes(), "text/html; charset=utf-8")
                return self._send(500, b"Could not build the dashboard", "text/plain")
            if path.startswith("/logs/"):
                logs = (dashboard.page_path(cfg).parent / "logs").resolve()
                f = (logs / path[len("/logs/"):]).resolve()
                if f.parent == logs and f.suffix == ".log" and f.is_file():
                    return self._send(200, f.read_bytes(), "text/plain; charset=utf-8")
            self._send(404, b"Not found", "text/plain")

        def do_POST(self):
            if urlparse(self.path).path != "/api/check" or self.headers.get(CHECK_HEADER) != "1":
                return self._send(404, b"Not found", "text/plain")
            if not lock.acquire(blocking=False):
                return self._send(409, b'{"error": "a check is already running"}', "application/json")
            try:
                results = check.check_all(cfg)
                dashboard.write(cfg)
            finally:
                lock.release()
            self._send(200, json.dumps(results).encode(), "application/json")

    return Handler


def serve(cfg, port: int, open_browser: bool = True) -> int:
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    except OSError as exc:
        print(f"Port {port} is busy ({exc}). Is the dashboard already running? "
              f"Open http://127.0.0.1:{port}/ or use --port.")
        return 1
    url = f"http://127.0.0.1:{port}/"
    print(f"Dashboard at {url}  (Ctrl+C to stop)")
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0

