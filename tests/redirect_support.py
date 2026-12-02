"""A local server that redirects every request to a second one, which records what reaches it.

For the clients that carry a member's token or the node's key (LS Login, REMS, the
archive): a redirect must never take them somewhere else.
"""

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer


def _serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@contextmanager
def redirecting():
    """Yields (url, reached): `url` answers 302 to the second server, and `reached`
    lists the headers and body of each request that got there."""
    reached = []

    class Elsewhere(BaseHTTPRequestHandler):
        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            reached.append((dict(self.headers), self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = _record

        def log_message(self, *args):
            pass

    target = _serve(Elsewhere)

    class Redirects(BaseHTTPRequestHandler):
        def _redirect(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/x")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _redirect

        def log_message(self, *args):
            pass

    source = _serve(Redirects)
    try:
        yield f"http://127.0.0.1:{source.server_address[1]}/start", reached
    finally:
        for server in (source, target):
            server.shutdown()
            server.server_close()
