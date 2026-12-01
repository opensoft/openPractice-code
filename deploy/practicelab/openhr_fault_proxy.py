"""QA-only proxy that drops one successful Company create response."""

import json
import os
import socket
from ssl import PROTOCOL_TLS_SERVER, SSLContext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit


COMPANY = "/api/resource/Company"
QUERY_FIELDS = {"filters", "fields", "limit_page_length"}


def company_target(method, path):
    request = urlsplit(path)
    if request.scheme or request.netloc or request.fragment:
        raise ValueError("Use a local Company route.")
    if method == "POST" and request.path == COMPANY and not request.query:
        return COMPANY
    if method == "GET" and request.path == COMPANY:
        query = parse_qsl(request.query, strict_parsing=True, max_num_fields=len(QUERY_FIELDS))
        if any(name not in QUERY_FIELDS for name, _ in query):
            raise ValueError("Unexpected Company query parameters.")
        return COMPANY + ("?" + urlencode(query) if query else "")
    if method == "GET" and request.path.startswith(COMPANY + "/") and not request.query:
        name = unquote(request.path[len(COMPANY) + 1:])
        if name and name not in (".", "..") and "/" not in name and '\\' not in name:
            return COMPANY + "/" + quote(name, safe="")
    raise ValueError("Unsupported Company route.")


class FaultProxy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        try:
            target = company_target(self.command, self.path)
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 65_536:
                raise ValueError("Unsupported Company request size.")
        except ValueError as error:
            self.send_error(400, str(error))
            return
        data = self.rfile.read(length)
        upstream = HTTPConnection("127.0.0.1", int(os.environ.get("PRACTICELAB_UPSTREAM_PORT", "8010")), timeout=30)
        try:
            headers = {
                "Authorization": self.headers["Authorization"],
                "Content-Type": "application/json",
            }
            if self.headers.get("X-Frappe-Site-Name"):
                headers["X-Frappe-Site-Name"] = self.headers["X-Frappe-Site-Name"]
            upstream.request(self.command, target, body=data, headers=headers)
            response = upstream.getresponse()
            body = response.read()
            drop = (
                200 <= response.status < 300
                and self.command == "POST"
                and target == COMPANY
                and json.loads(data)["company_name"] == "Synthetic Lost Response LLC"
            )
            if drop:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.send_response(response.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            upstream.close()


class TLSFaultServer(ThreadingHTTPServer):
    def __init__(self, address, context):
        super().__init__(address, FaultProxy)
        self.socket = context.wrap_socket(self.socket, server_side=True)


if __name__ == "__main__":
    context = SSLContext(PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        "/etc/practicelab-openhr-proxy/cert.pem", "/etc/practicelab-openhr-proxy/key.pem",
    )
    with TLSFaultServer(("127.0.0.1", 8011), context) as server:
        server.serve_forever()
