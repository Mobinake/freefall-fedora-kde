"""The test site for the Safari cases, served inside the VM on loopback only.

    python3 site_server.py <site dir>        # http://127.0.0.1:8080

Pages are tests/e2e_macos/site. `slow.html?delay=N` answers after N seconds
(at most 30), so a case can test that the agent waits for a page to load.
Stdlib only.
"""

from __future__ import annotations

import functools
import socketserver
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOST, PORT = "127.0.0.1", 8080


def slow_delay(path: str) -> float:
    url = urlparse(path)
    if url.path != "/slow.html":
        return 0.0
    try:
        return max(0.0, min(30.0, float(parse_qs(url.query).get("delay", ["4"])[0])))
    except ValueError:
        return 0.0


class LoopbackHTTPServer(ThreadingHTTPServer):
    """No reverse lookup of its own address: HTTPServer.server_bind calls
    socket.getfqdn, a PTR query that on a Mac with no Local Network decision
    opens "Allow 'Python' to find devices on local networks?" (tests/loopback_http.py)."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        delay = slow_delay(self.path)
        if delay:
            time.sleep(delay)
        super().do_GET()

    def log_message(self, fmt, *args):
        pass


def main() -> None:
    handler = functools.partial(Handler, directory=sys.argv[1])
    LoopbackHTTPServer((HOST, PORT), handler).serve_forever()


if __name__ == "__main__":
    main()
