"""Loopback-only Siteverify fixture for disposable browser QA."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
from urllib.parse import parse_qs


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/ready" else 404)
        self.end_headers()

    def do_POST(self):
        if self.path != "/siteverify":
            self.send_error(404)
            return
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        token = fields.get("response", [""])[0]
        valid = fields.get("secret") == ["qa-turnstile-secret"] and bool(re.fullmatch(r"qa-[a-f0-9-]{36}", token))
        verdict = {"success": valid, "hostname": "127.0.0.1", "action": "practice_join"}
        if token == "qa-wrong-host":
            verdict.update(success=True, hostname="example.invalid")
        if token == "qa-wrong-action":
            verdict.update(success=True, action="other")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(verdict).encode())


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8014), Fixture).serve_forever()
