"""Local-only demo host. The data directory must be dedicated to synthetic records."""

from argparse import ArgumentParser
from collections import OrderedDict
from http.cookies import SimpleCookie
from mimetypes import guess_type
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from socket import gethostname
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from open_practice.patient_portal.workflows import Held, SlotTaken

from portal import PortalUI
from portal_model import FlutterPortal
from practice import PRACTICE, Practice

CSS = Path(__file__).with_name("style.css").read_bytes()
COOKIE = "openpractice_demo"
API = "/api/portal"
FORMS = ("Content-Security-Policy", "default-src 'none'; style-src 'self'; "
         "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
FLUTTER = ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
           "style-src 'self' 'unsafe-inline'; worker-src 'self' blob:; img-src 'self' data: blob:; "
           "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")


def web_assets(root):
    if root is None:
        return {}
    if not (root / "main.dart.js").is_file():
        raise ValueError("Pass the built Flutter web directory.")
    files = {"/flutter/" + path.relative_to(root).as_posix(): path for path in root.rglob("*")
             if path.is_file() and not path.is_symlink()}
    files["/flutter/"] = files["/flutter/index.html"]
    return files


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    @property
    def flutter(self):
        return self.path == API and bool(self.server.assets)

    @property
    def cookie(self):
        return COOKIE + "_flutter" if self.flutter else COOKIE

    def reply(self, data=b"", code=200, mime="text/html", sid=None):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(*(FLUTTER if self.path.startswith("/flutter/") else FORMS))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if sid:
            self.send_header("Set-Cookie", f"{self.cookie}={sid}; Path=/; HttpOnly; SameSite=Strict")
        if code == 303:
            self.send_header("Location", API if self.flutter else "/")
        self.end_headers()
        self.wfile.write(data)

    def same_host(self):
        host = self.headers.get("Host", "")
        try:
            target = urlsplit("//" + host)
            if target.netloc != host or target.username is not None:
                return False
            if target.hostname not in ("127.0.0.1", "localhost", gethostname()):
                return False
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            source = urlsplit(origin)
            return (source.scheme == "http" and source.netloc == host
                    and not (source.path or source.query or source.fragment))
        except ValueError:
            return False

    def browser(self):
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get(self.cookie)
        sid = cookie.value if cookie else ""
        now = monotonic()
        pool = self.server.browsers
        while pool and next(iter(pool.values()))[0] < now - 3600:
            pool.popitem(last=False)[1][1].sign_out()
        _, ui = pool.pop(sid, (None, None))
        if ui is None or isinstance(ui, FlutterPortal) != self.flutter:
            ui_class = FlutterPortal if self.flutter else PortalUI
            sid, ui = token_urlsafe(32), ui_class(self.server.practice)
            ui.flutter_available = bool(self.server.assets)
        pool[sid] = (now, ui)
        if len(pool) > 32:
            pool.popitem(last=False)[1][1].sign_out()
        return sid, ui

    def do_GET(self):
        if self.path == "/healthz":
            with self.server.practice.connection() as db:
                db.execute("SELECT id FROM logins LIMIT 1").fetchone()
            return self.reply(b"ok", mime="text/plain")
        if not self.same_host():
            return self.reply(code=403)
        asset = self.server.assets.get(self.path.partition("?")[0])
        if asset is not None:
            return self.reply(asset.read_bytes(), mime=guess_type(str(asset))[0] or "application/octet-stream")
        if self.path == "/style.css":
            return self.reply(CSS, mime="text/css")
        if self.path != "/" and not self.flutter:
            return self.reply(code=404)
        with self.server.lock:
            sid, ui = self.browser()
            try:
                page = ui.render()
            except (PermissionError, Held):
                ui.sign_out()
                page = ui.render()
        self.reply(page.encode(), mime="application/json" if self.flutter else "text/html", sid=sid)

    def do_POST(self):
        if not self.same_host() or (self.path != "/" and not self.flutter):
            return self.reply(code=403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=8, strict_parsing=True)
            action, = fields.pop("action")
            refs = fields.pop("ref", [])
            if fields:
                raise ValueError
        except (KeyError, ValueError):
            return self.reply(code=400)
        # A single process owns this synthetic site. Serialize all UI commands
        # including read-before-write operations that span several owner calls.
        with self.server.lock:
            sid, ui = self.browser()
            if action not in ui.actions:
                return self.reply(b'This form expired. <a href="/">Return to the portal</a>', 409)
            prior = ui.who
            try:
                ui.act(action, refs)
            except SlotTaken:
                ui.offers = ()
                ui.message = "That time was taken. Search again for current openings."
            except (ValueError, PermissionError, Held):
                ui.offers = ()
                ui.message = "Check your selection. The available records may have changed."
            if prior != ui.who:
                entry = self.server.browsers.pop(sid)
                sid = token_urlsafe(32)
                self.server.browsers[sid] = entry
        self.reply(code=303, sid=sid)

    def log_message(self, *_):
        # Keep request details and local activity out of the server log.
        pass


def serve(directory, host="127.0.0.1", port=8030, *, web=None, display_name=PRACTICE):
    practice = Practice(directory, display_name=display_name)
    assets = web_assets(web)
    server = ThreadingHTTPServer((host, port), Handler)
    server.assets = assets
    server.practice = practice
    server.lock = Lock()
    server.browsers = OrderedDict()
    return server


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--container", action="store_true", help="Internal Docker network only")
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--flutter-web", type=Path, help="Optional trusted Flutter build/web directory")
    args = parser.parse_args()
    with serve(args.data, "0.0.0.0" if args.container else "127.0.0.1", web=args.flutter_web) as http:
        http.serve_forever()
