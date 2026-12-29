#!/usr/bin/env python3
"""Test double for llama-server: binds --host/--port, answers /health 200.

Only what runner_manager checks: argv parsing for --port/--host and a 200 on
/health. Never used against a real model; keeps the runner tests hermetic.
"""
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


def main() -> None:
    port = 5199
    host = "127.0.0.1"
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            port = int(argv[i + 1])
        if a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            if self.path.startswith("/health"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    HTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
