"""Localhost-only HTTP server: the viewer page, a server-sent event stream and start/stop."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VIEWER = Path(__file__).with_name("viewer.html")


def make_server(hub, control, port=8765):
    """control(action) handles 'start' and 'stop' and returns a short status string."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _local(self):
            # Refuse other host names (DNS rebinding) so pages elsewhere cannot read frames.
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return False
            return True

        def _send(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._local():
                return
            if self.path.split("?")[0] == "/":
                self._send(200, "text/html; charset=utf-8", VIEWER.read_bytes())
            elif self.path == "/events":
                self._stream()
            else:
                self.send_error(404)

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            generation, index = -1, 0
            try:
                while True:
                    current, events = hub.read(generation, index)
                    if current != generation:
                        generation, index = current, 0
                        self.wfile.write(b'data: {"type":"reset"}\n\n')
                    if events:
                        self.wfile.write("".join(f"data: {e}\n\n" for e in events).encode())
                        index += len(events)
                    else:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except OSError:  # the browser went away
                return

        def do_POST(self):
            if not self._local():
                return
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{self.headers.get('Host')}":
                self.send_error(403)
                return
            action = self.path.lstrip("/")
            if action not in ("start", "stop"):
                self.send_error(404)
                return
            body = json.dumps(dict(status=control(action))).encode()
            self._send(200, "application/json", body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server
