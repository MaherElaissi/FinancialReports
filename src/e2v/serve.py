"""Local web server for the dashboard, so its "Check connections" button can run the check.

`python -m e2v.pipeline dashboard` starts it on http://127.0.0.1:<port>/ (this computer only)
and opens the browser. It serves the dashboard (rebuilt on each load) and data/logs/, nothing
else from data/. POST /api/check runs the same checks as `python -m e2v.pipeline check`;
POST /api/run starts the job in the background (scripts/run.ps1 -Session Manual).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import check, dashboard
from .state import State

log = logging.getLogger(__name__)
RUN_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run.ps1"
CHECK_HEADER = "X-E2V-Check"  # a custom header: other websites can't send it to localhost
                              # without a CORS preflight, which this server never answers


def running_job(cfg) -> dict | None:
    """The run in progress, if any (started, not finished, not stale)."""
    cutoff = dt.datetime.now() - dt.timedelta(hours=dashboard.STALE_HOURS)
    for j in State(cfg.path(cfg.storage.state_db)).jobs(10):
        if not j["finished_at"] and dt.datetime.fromisoformat(j["started_at"]) > cutoff:
            return j
    return None


def start_run() -> None:
    """Start scripts/run.ps1 -Session Manual detached: it keeps going if the server stops,
    takes the same run lock as the scheduled task and logs to data/logs/<date>_Manual.log."""
    flags = 0
    if os.name == "nt":
        # A hidden console of its own: Ctrl+C on the dashboard doesn't reach it. Not
        # DETACHED_PROCESS: powershell.exe without any console exits without running the script.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RUN_SCRIPT),
         "-Session", "Manual"],
        cwd=RUN_SCRIPT.parents[1], creationflags=flags, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_handler(cfg):
    lock = threading.Lock()  # one check at a time
    started = {"at": None}   # last run started here: it takes a few seconds to show in state.db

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

        def _json(self, code: int, data) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def do_POST(self):
            path = urlparse(self.path).path
            if self.headers.get(CHECK_HEADER) != "1" or path not in ("/api/check", "/api/run"):
                return self._send(404, b"Not found", "text/plain")
            if path == "/api/run":
                with lock:
                    job = running_job(cfg)
                    if job:
                        return self._json(409, {"error": f"a run is already in progress "
                                                         f"(started {job['started_at'][11:16]})"})
                    if started["at"] and dt.datetime.now() - started["at"] < dt.timedelta(minutes=1):
                        return self._json(409, {"error": "a run was just started"})
                    try:
                        start_run()
                        started["at"] = dt.datetime.now()
                    except OSError as exc:
                        return self._json(500, {"error": f"could not start the run: {exc}"})
                log.info("Started a manual run")
                return self._json(202, {"started": True})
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

