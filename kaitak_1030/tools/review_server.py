"""Serve kaitak_1030/review/ and save labels to kaitak_1030/labels_1030.json.

Usage: python review_server.py [port=8777]
"""
import json
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "review"
LABELS = ROOT / "labels_1030.json"


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/labels":
            if not LABELS.exists():
                self.send_error(404)
                return
            body = LABELS.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def do_POST(self):
        if self.path != "/save":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n))
        LABELS.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8777
    print(f"review: http://127.0.0.1:{port}/  -> saves {LABELS}")
    ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=str(REVIEW))).serve_forever()
