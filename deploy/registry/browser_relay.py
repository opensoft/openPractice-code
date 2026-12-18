"""Run the synthetic browser through a loopback-only TLS relay to an internal bench."""

import os
import socket
import socketserver
import subprocess
import sys
import threading

# Carry encrypted traffic over docker exec. No published ports, extra Docker
# network or default route are needed, even for a browser in a private netns.
BRIDGE = """
import os
import select
import socket
import sys

with socket.create_connection(("127.0.0.1", 8443), timeout=15) as tls:
    tls.settimeout(None)
    while True:
        ready, _, _ = select.select([0, tls], [], [], 120)
        if not ready:
            break
        if 0 in ready:
            data = os.read(0, 65536)
            if not data:
                break
            tls.sendall(data)
        if tls in ready:
            data = tls.recv(65536)
            if not data:
                break
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
"""


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        # A closed Chromium connection also ends this single-use stream.
        subprocess.run(
            ["docker", "exec", "-i", self.server.bench, "env/bin/python", "-B", "-c", BRIDGE],
            stdin=self.request, stdout=self.request, stderr=subprocess.DEVNULL,
            check=False, timeout=600,
        )


def main(bench):
    if not bench.startswith("openpractice-registry-") or not bench.endswith("-bench"):
        raise ValueError("Expected the disposable registry bench")
    if os.environ.get("GITHUB_ACTIONS") == "true" and not os.environ.get(
        "REGISTRY_BENCH_FRAPPE_VERSION", ""
    ).startswith("15."):
        if {name for _, name in socket.if_nameindex()} != {"lo"}:
            raise RuntimeError("Browser requires a loopback-only network namespace")
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay) as server:
        server.bench = bench
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(os.environ, REGISTRY_BROWSER_ORIGIN=f"https://127.0.0.1:{server.server_address[1]}")
            return subprocess.call([sys.executable, "tests/registry/browser_acceptance.py"], env=env)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
