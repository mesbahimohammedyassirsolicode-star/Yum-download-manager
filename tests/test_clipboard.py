"""Clipboard monitor tests: extraction, store, server integration, real X11 clipboard."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from clipboard import SuggestionStore, classify_url, extract_urls  # noqa: E402

SIZE = 2 * 1024 * 1024
DATA = bytes((i * 13 + 7) % 256 for i in range(SIZE))
SHA = hashlib.sha256(DATA).hexdigest()


def test_extract():
    text = ("شوف هاد الرابط https://example.com/files/My%20Setup.exe, "
            "ولا https://cdn.x.com/v/master.m3u8?tok=9. "
            "صفحة عادية https://example.com/about و magnet:?xt=urn:btih:abc")
    urls = extract_urls(text)
    assert urls[0] == "https://example.com/files/My%20Setup.exe", urls
    assert classify_url(urls[0]) == "file"
    assert classify_url(urls[1]) == "hls"
    assert classify_url(urls[2]) is None
    assert extract_urls("no links here") == []
    assert extract_urls("https://x.com/a.zip https://x.com/a.zip") == ["https://x.com/a.zip"]
    print("PASS extract/classify (file, hls, page ignored, dedupe, punctuation)")


def test_store():
    tmp = tempfile.mkdtemp()
    store = SuggestionStore(tmp)
    added = store.consider_text("dl https://x.com/a.zip and https://x.com/about", set())
    assert len(added) == 1 and added[0]["filename"] == "a.zip"
    assert store.consider_text("again https://x.com/a.zip", set()) == []  # pending dedupe
    assert store.consider_text("https://x.com/b.mp4", {"https://x.com/b.mp4"}) == []  # already queued
    assert store.dismiss(added[0]["id"]) is True
    assert store.consider_text("https://x.com/a.zip", set()) == []  # dismissed hash remembered
    raw = open(store.path, encoding="utf-8").read()
    assert "https://x.com/a.zip" not in raw.split('"dismissed"')[1].split("]")[0]  # hash only
    store2 = SuggestionStore(tmp)  # persistence
    assert store2.consider_text("https://x.com/a.zip", set()) == []
    h = store2.consider_text("https://x.com/live/master.m3u8", set())
    assert h and h[0]["kind"] == "hls" and h[0]["filename"] == "master.mp4"
    assert store2.accept(h[0]["id"])["url"].endswith("master.m3u8")
    assert store2.list() == []
    print("PASS store (dedupe, queue skip, dismiss hash memory, persistence, accept)")


class FileSrv:
    def __init__(self):
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", str(SIZE))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"clip-v1"')
                self.end_headers()

            def do_GET(self):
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
                    self.end_headers(); self.wfile.write(body); return
                self.send_response(200)
                self.send_header("Content-Length", str(SIZE))
                self.end_headers(); self.wfile.write(DATA)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def stop(self):
        self.srv.shutdown()


def req(path, data=None, port=8796):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET")
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())


def wait_suggestion(filename, timeout=12):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for s in req("/api/suggestions")["suggestions"]:
            if s["filename"] == filename:
                return s
        time.sleep(0.3)
    raise AssertionError(f"suggestion {filename} never appeared: {req('/api/suggestions')}")


def wait_done(filename, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for it in req("/api/list")["items"]:
            if it["filename"] == filename and it["status"] == "done":
                return it
            if it["filename"] == filename and it["status"] == "error":
                raise AssertionError(it["error"])
        time.sleep(0.3)
    raise AssertionError(f"{filename} never done")


def start_ydm(tmp, clip_file=None, extra_env=None):
    env = dict(os.environ)
    if clip_file:
        env["YDM_CLIPBOARD_FILE"] = clip_file
    if extra_env:
        env.update(extra_env)
    ydm_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.Popen([sys.executable, "ydm.py", "serve", "--port", "8796",
                             "--dir", os.path.join(tmp, "downloads")],
                            cwd=ydm_dir, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    for _ in range(60):
        try:
            if req("/api/ping")["ok"]:
                return proc
        except Exception:
            time.sleep(0.2)
    raise AssertionError("YDM did not start")


def test_integration():
    srv = FileSrv()
    tmp = tempfile.mkdtemp(prefix="ydm-clip-")
    clip = os.path.join(tmp, "clip.txt")
    open(clip, "w", encoding="utf-8").write("")
    proc = start_ydm(tmp, clip_file=clip)
    try:
        info = req("/api/suggestions")
        assert info["clipboard"]["available"] and info["clipboard"]["backend"] == "file", info

        open(clip, "w", encoding="utf-8").write(f"حمّل هادا {srv.base}/a.zip من فضلك")
        sugg = wait_suggestion("a.zip")
        print("PASS clipboard URL -> suggestion appeared")
        req(f"/api/suggestions/{sugg['id']}/accept", {})
        done = wait_done("a.zip")
        assert hashlib.sha256(open(done["dest"], "rb").read()).hexdigest() == SHA
        print("PASS accept -> download done, checksum OK")

        open(clip, "w", encoding="utf-8").write("https://example.com/about-us")
        time.sleep(2.0)
        assert req("/api/suggestions")["suggestions"] == []
        print("PASS plain page URL ignored")

        open(clip, "w", encoding="utf-8").write(f"{srv.base}/b.mp4")
        sugg = wait_suggestion("b.mp4")
        req(f"/api/suggestions/{sugg['id']}/dismiss", {})
        open(clip, "w", encoding="utf-8").write("something else")
        time.sleep(1.2)
        open(clip, "w", encoding="utf-8").write(f"again {srv.base}/b.mp4")
        time.sleep(2.0)
        assert req("/api/suggestions")["suggestions"] == []
        print("PASS dismiss remembered (same URL not re-suggested)")

        req("/api/settings", {"clipboard": False})
        open(clip, "w", encoding="utf-8").write(f"{srv.base}/c.zip")
        time.sleep(2.0)
        assert req("/api/suggestions")["suggestions"] == []
        req("/api/settings", {"clipboard": True})
        open(clip, "w", encoding="utf-8").write("reset")
        time.sleep(1.2)
        open(clip, "w", encoding="utf-8").write(f"{srv.base}/c.zip")
        wait_suggestion("c.zip")
        print("PASS settings toggle off/on respected")

        open(clip, "w", encoding="utf-8").write(f"{srv.base}/live/master.m3u8")
        sugg = wait_suggestion("master.mp4")
        assert sugg["kind"] == "hls"
        print("PASS HLS clipboard URL -> hls suggestion with .mp4 name")
    finally:
        proc.terminate()
        srv.stop()


def test_real_x11_clipboard():
    if not shutil.which("Xvfb"):
        print("SKIP real X11 clipboard (no Xvfb)")
        return
    srv = FileSrv()
    tmp = tempfile.mkdtemp(prefix="ydm-clip-x11-")
    xvfb = subprocess.Popen(["Xvfb", ":99", "-screen", "0", "800x600x24"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    helper = None
    proc = None
    try:
        time.sleep(1.0)
        env = dict(os.environ, DISPLAY=":99")
        helper_code = (
            "import tkinter, time, sys\n"
            "r = tkinter.Tk(); r.withdraw()\n"
            "r.clipboard_clear(); r.clipboard_append(sys.argv[1]); r.update()\n"
            "open(sys.argv[2], 'w').write('ready')\n"
            "while True:\n    r.update(); time.sleep(0.05)\n"
        )
        ready = os.path.join(tmp, "ready")
        helper = subprocess.Popen([sys.executable, "-c", helper_code,
                                   f"real clipboard {srv.base}/real.zip", ready], env=env)
        for _ in range(50):
            if os.path.exists(ready):
                break
            time.sleep(0.2)
        proc = start_ydm(tmp, extra_env={"DISPLAY": ":99"})
        info = req("/api/suggestions")
        assert info["clipboard"]["backend"] == "tkinter", info
        wait_suggestion("real.zip")
        print("PASS real X11 clipboard (tkinter backend) -> suggestion")
    finally:
        if proc:
            proc.terminate()
        if helper:
            helper.terminate()
        xvfb.terminate()
        srv.stop()


def main():
    test_extract()
    test_store()
    test_integration()
    test_real_x11_clipboard()
    print("ALL CLIPBOARD TESTS PASSED")


if __name__ == "__main__":
    main()
