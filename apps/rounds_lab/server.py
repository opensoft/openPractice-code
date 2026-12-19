"""Local synthetic demo. Start from the code root with PYTHONPATH=src."""
from argparse import ArgumentParser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock
from urllib.parse import parse_qs

from lab import Lab
from views import document

CSS = Path(__file__).with_name("style.css").read_bytes()


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def reply(self, data, status=200, mime="text/html"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; "
                         "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def show(self, lab, error=False):
        # Each form has one use. No sessions survive process exit or move between tabs.
        token = token_urlsafe(24)
        try:
            page = document(lab, token, error)
        except PermissionError:
            # An expired selection can invalidate the page as well as the action.
            lab.act("accounts", {})
            page = document(lab, token, error=True)
        with self.server.pool_lock:
            pool = self.server.walkthroughs
            pool[token] = lab
            if len(pool) > 32:
                pool.popitem(last=False)
        self.reply(page.encode())

    def do_GET(self):
        if self.path == "/":
            self.show(Lab())
        elif self.path == "/style.css":
            self.reply(CSS, mime="text/css")
        else:
            self.reply(b"", 404)

    def do_POST(self):
        if self.path != "/" or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.reply(b"", 400)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2048:
                raise ValueError
            fields = parse_qs(self.rfile.read(size).decode("ascii"), max_num_fields=20)
            token, = fields.pop("token")
            action, = fields.pop("action")
        except (ValueError, KeyError):
            return self.reply(b"", 400)
        with self.server.pool_lock:
            lab = self.server.walkthroughs.pop(token, None)
        if lab is None:
            return self.reply(b'This step has expired. <a href="/">Restart the exercise</a>', 409)
        try:
            lab.act(action, fields)
        except (PermissionError, ValueError):
            return self.show(lab, error=True)
        self.show(lab)

    def log_message(self, *_):
        # Keep the local fixture quiet and avoid persisting request details.
        pass


def serve(host="127.0.0.1", port=8030):
    server = ThreadingHTTPServer((host, port), Handler)
    server.pool_lock = Lock()
    server.walkthroughs = OrderedDict()
    return server


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--container", action="store_true",
                        help="Use only inside a container with the port published on loopback.")
    args = parser.parse_args()
    with serve("0.0.0.0" if args.container else "127.0.0.1") as http:
        http.serve_forever()
