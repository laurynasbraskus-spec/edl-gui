"""Local HTTP front of the controller. Listens on 127.0.0.1 only; every API call needs
the token printed at start, and the Host header is checked against DNS rebinding."""
import hmac
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .controller import ROOT, Refused

STATIC = Path(__file__).resolve().parent / "static"
FILES = {
    "/": (STATIC / "index.html", "text/html"),
    "/app.js": (STATIC / "app.js", "text/javascript"),
    "/panel.css": (STATIC / "panel.css", "text/css"),
    "/design/tokens.css": (ROOT / "design" / "tokens.css", "text/css"),
    "/design/components.css": (ROOT / "design" / "components.css", "text/css"),
}
CSP = ("default-src 'none'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
       "frame-ancestors 'none'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com")
MAX_BODY = 64 * 1024


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self._send(403, {"error": "Bad host"})
        return False

    def _token_ok(self):
        given = self.headers.get("X-Token", "").encode()
        if hmac.compare_digest(given, self.server.token.encode()):
            return True
        self._send(401, {"error": "Wrong or missing token. Open the link printed in the terminal."})
        return False

    def do_GET(self):
        if not self._host_ok():
            return
        if self.path in FILES:
            path, ctype = FILES[self.path]
            self._send(200, path.read_bytes(), ctype)
        elif self.path not in ("/api/state", "/api/events"):
            self._send(404, {"error": "Not found"})
        elif self._token_ok():
            if self.path == "/api/state":
                self._send(200, self.server.controller.snapshot())
            else:
                self._events()

    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        ctl, version, seq = self.server.controller, -1, 0
        try:
            while not ctl.closed:
                with ctl.cond:
                    if ctl.version == version and ctl.log_seq == seq:
                        ctl.cond.wait(10)
                    msg = {"logs": [entry for entry in ctl.logs if entry["seq"] > seq]}
                    if ctl.version != version:
                        msg["state"] = ctl.snapshot()
                    version, seq = ctl.version, ctl.log_seq
                self.wfile.write(f"data: {json.dumps(msg)}\n\n".encode())
        except OSError:
            pass  # the page was closed

    def do_POST(self):
        if not self._host_ok() or not self._token_ok():
            return
        ctl = self.server.controller
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= MAX_BODY:
                return self._send(413, {"error": "Request too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            if self.path == "/api/action":
                args = body.get("args") or {}
                if not isinstance(args, dict):
                    raise ValueError("args must be an object")
                ctl.action(body.get("action"), args)
            elif self.path == "/api/settings":
                ctl.configure(body)
            elif self.path == "/api/sim" and ctl.sim:
                ctl.sim.control(body.get("do"), body.get("fault", "none"))
            else:
                return self._send(404, {"error": "Not found"})
        except Refused as err:
            return self._send(409, {"error": str(err)})
        except (ValueError, TypeError) as err:
            return self._send(400, {"error": f"Bad request: {err}"})
        self._send(200, {"ok": True})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, controller, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.controller = controller
        self.token = secrets.token_urlsafe(24)

    @property
    def url(self):
        # After '#', so the token never reaches a server log or a Referer header.
        return f"http://127.0.0.1:{self.server_address[1]}/#{self.token}"
