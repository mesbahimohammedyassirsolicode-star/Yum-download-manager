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
    env = dict(os.environ, YDM_SETUP_NO_LAUNCH="1")
    proc = subprocess.Popen([sys.executable, "ydm.py", "serve", "--port", "8798", "--dir", dl_dir],
                            cwd=ydm_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(50):
            try:
                ping = req("/api/ping"); break
            except Exception:
                time.sleep(0.2)
        assert ping["ok"] and ping["version"] == "0.9", ping
        print("PASS /api/ping version 0.8")

        # ---- first-run setup ----
        setup_html = urllib.request.urlopen("http://127.0.0.1:8798/setup").read().decode()
        assert "Choose your browser" in setup_html and "Extension connected" in setup_html
        print("PASS /setup page renders")
        browsers = req("/api/setup/browsers")
        ids = [b["id"] for b in browsers["browsers"]]
        assert ids == ["chrome", "edge", "brave", "opera", "firefox"], ids
        assert browsers["extension_dir"].endswith("extension"), browsers
        assert os.path.isfile(os.path.join(browsers["extension_dir"], "manifest.json"))
        print("PASS /api/setup/browsers lists 5 browsers + real extension dir")
        prep = req("/api/setup/prepare", {"browser": "chrome"})
        assert prep["ok"] and prep["page"] == "chrome://extensions", prep
        assert any("Load unpacked" in s for s in prep["steps"]), prep
        assert prep["launched"] is False  # YDM_SETUP_NO_LAUNCH in tests
        print("PASS /api/setup/prepare returns guided steps (launch suppressed in test)")
        status = req("/api/setup/status")
        assert status["extension_seen"] is False and status["setup_done"] is False, status
        # simulate the extension's first ping (extension Origin header)
        r = urllib.request.Request("http://127.0.0.1:8798/api/ping",
                                   headers={"Origin": "chrome-extension://testid"})
        json.load(urllib.request.urlopen(r))
        status = req("/api/setup/status")
        assert status["extension_seen"] is True and status["setup_done"] is True, status
        print("PASS extension ping flips setup status to connected + done")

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

        # --- v0.8: stats/settings/bulk APIs ---
        r = req("/api/settings", {"concurrent": 3, "connections": 16, "limit_kbps": 250})
        assert r["settings"]["concurrent"] == 3 and r["settings"]["connections"] == 16, r
        lst = req("/api/list")
        assert lst["settings"]["concurrent"] == 3 and lst["stats"]["done"] >= 1, lst.get("stats")
        with open(os.path.join(dl_dir, ".ydm-settings.json")) as fh:
            assert json.load(fh)["connections"] == 16
        r = req("/api/pause-all", {}); assert r["ok"] and r["count"] >= 0
        r = req("/api/open-folder", {"id": good["id"]})
        assert r["ok"] and r["path"].endswith("secret.zip"), r
        r = req("/api/clear-done", {})
        assert r["ok"] and r["count"] >= 1, r
        lst = req("/api/list")
        assert all(i["id"] != good["id"] for i in lst["items"])
        print("PASS v0.8 APIs: settings persisted, stats, open-folder, clear-done")
        print("ALL INTEGRATION TESTS PASSED")
    finally:
        proc.terminate()
        gated.shutdown()


if __name__ == "__main__":
    main()
