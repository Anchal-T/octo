"""A real HTTP server on the loopback address for tests that download things.

`routes` maps a request path to (status, headers, body) or (status, headers, body,
delay_seconds). Unknown paths answer 404. `seen` records (path, User-Agent) per request.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LoopbackServer:
    """Serves whatever `routes` says: path -> (status, headers, body, delay_s)."""

    def __init__(self):
        self.routes = {}
        self.seen = []
        routes, seen = self.routes, self.seen

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("User-Agent")))
                status, headers, body, *rest = routes.get(
                    self.path, (404, {}, b"not found")
                )
                if rest:
                    threading.Event().wait(rest[0])
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
