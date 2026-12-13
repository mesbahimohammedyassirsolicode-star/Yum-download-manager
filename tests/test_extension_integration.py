"""Integration test: extension-style /api/add with Cookie+Referer against a gated server."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIZE = 3 * 1024 * 1024
DATA = bytes((i * 17 + 3) % 256 for i in range(SIZE))
SHA = hashlib.sha256(DATA).hexdigest()


class Gated(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _allowed(self):
        cookie = self.headers.get("Cookie") or ""
        referer = self.headers.get("Referer") or ""
        return "session=abc123" in cookie and "example.com" in referer

    def do_HEAD(self):
        if not self._allowed():
            self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Length", str(SIZE))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", '"gated-v1"')
        self.end_headers()

    def do_GET(self):
        if not self._allowed():
            self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers(); return
        rh = self.headers.get("Range")
        if rh:
            m = re.match(r"bytes=(\d+)-(\d*)", rh)
            start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else SIZE - 1
            end = min(end, SIZE - 1)
            body = DATA[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{SIZE}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(SIZE))
            self.end_headers()
            self.wfile.write(DATA)


def req(path, data=None, port=8798):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())


def wait_status(item_id, want, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        items = req("/api/list")["items"]
        for it in items:
            if it["id"] == item_id and it["status"] == want:
                return it
        time.sleep(0.4)
    raise AssertionError(f"item {item_id} never reached {want}: {items}")


def main():
    gated = ThreadingHTTPServer(("127.0.0.1", 0), Gated)
    threading.Thread(target=gated.serve_forever, daemon=True).start()
    gport = gated.server_address[1]
    url = f"http://127.0.0.1:{gport}/secret/file.zip"

    tmp = tempfile.mkdtemp(prefix="ydm-ext-")
    dl_dir = os.path.join(tmp, "downloads")
    ydm_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.Popen([sys.executable, "ydm.py", "serve", "--port", "8798", "--dir", dl_dir],
                            cwd=ydm_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(50):
            try:
                ping = req("/api/ping"); break
            except Exception:
                time.sleep(0.2)
        assert ping["ok"] and ping["version"] == "0.5", ping
        print("PASS /api/ping version 0.5")

        # without cookie/referer -> gated server refuses -> error status
        bad = req("/api/add", {"url": url, "connections": 4})["item"]
        wait_status(bad["id"], "error")
        print("PASS gated download without cookie fails (403)")

        # extension-style: filename + referer + cookie -> succeeds
        good = req("/api/add", {
            "url": url, "filename": "secret.zip", "connections": 4,
            "referer": "https://example.com/page", "cookie": "session=abc123",
        })["item"]
        assert good["filename"] == "secret.zip" and good["category"] == "Archives", good
        done = wait_status(good["id"], "done")
        h = hashlib.sha256(open(done["dest"], "rb").read()).hexdigest()
        assert h == SHA, h
        print("PASS gated download with cookie+referer: done, checksum OK, category Archives")

        # cookie must not be persisted or exposed
        queue = open(os.path.join(dl_dir, ".ydm-queue.json"), encoding="utf-8").read()
        assert "abc123" not in queue, "cookie leaked to disk"
        listed = json.dumps(req("/api/list"))
        assert "abc123" not in listed, "cookie leaked via API"
        print("PASS cookie never persisted or exposed")
        print("ALL INTEGRATION TESTS PASSED")
    finally:
        proc.terminate()
        gated.shutdown()


if __name__ == "__main__":
    main()
