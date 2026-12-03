"""Local alert delivery test sink. Never deploy this instead of paging integration."""

import json
from collections import deque
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

alerts: deque[dict[str, object]] = deque(maxlen=100)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/alerts":
            self.send_error(404)
            return
        body = json.dumps(list(alerts)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path not in {"/page", "/ticket"}:
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if not 0 < size <= 1024 * 1024:
            self.send_error(413)
            return
        try:
            payload = json.loads(self.rfile.read(size))
        except json.JSONDecodeError:
            self.send_error(400)
            return
        alerts.append(
            {
                "route": self.path,
                "received_at": datetime.now(UTC).isoformat(),
                "payload": payload,
            }
        )
        print(json.dumps(alerts[-1]), flush=True)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 9095), Handler).serve_forever()
