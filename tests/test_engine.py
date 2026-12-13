"""Engine tests with a local Range-capable, throttling test server."""
import hashlib
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine import Download  # noqa: E402

SIZE = 6 * 1024 * 1024
DATA = bytes((i * 31 + 7) % 256 for i in range(SIZE))
EXPECTED_SHA = hashlib.sha256(DATA).hexdigest()
ETAG = '"ydm-test-v1"'

served = {"bytes": 0}
served_lock = threading.Lock()
THROTTLE_BPS = 250 * 1024  # per connection, for the speed test


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(SIZE))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", ETAG)
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        range_header = self.headers.get("Range")
        if path == "/norange":
            body = DATA
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if range_header:
            m = re.match(r"bytes=(\d+)-(\d*)", range_header)
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else SIZE - 1
            end = min(end, SIZE - 1)
            body = DATA[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{SIZE}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", ETAG)
            self.end_headers()
        else:
            body = DATA
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", ETAG)
            self.end_headers()
        throttle = "throttle=1" in self.path
        sent = 0
        t0 = time.monotonic()
        view = memoryview(body)
        while sent < len(body):
            chunk = view[sent:sent + 64 * 1024]
            try:
                self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                break
            sent += len(chunk)
            with served_lock:
                served["bytes"] += len(chunk)
            if throttle:
                expected = sent / THROTTLE_BPS
                elapsed = time.monotonic() - t0
                if expected > elapsed:
                    time.sleep(expected - elapsed)


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def sha_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def test_segmented(base, tmp):
    dest = os.path.join(tmp, "seg.bin")
    d = Download(f"{base}/file.bin", dest, connections=8, sha256=EXPECTED_SHA)
    t0 = time.time()
    status = d.start()
    dt = time.time() - t0
    assert status == "done", status
    assert sha_of(dest) == EXPECTED_SHA
    assert os.path.getsize(dest) == SIZE
    print(f"PASS segmented: {SIZE/1048576:.0f} MB, checksum OK, {dt:.2f}s, segments={len(d.segments)}")


def test_resume(base, tmp):
    dest = os.path.join(tmp, "resume.bin")
    d = Download(f"{base}/file.bin?throttle=1", dest, connections=4)
    t = threading.Thread(target=d.start, daemon=True)
    t.start()
    time.sleep(2.0)
    d.pause()
    t.join(timeout=10)
    assert d.status == "paused", d.status
    part_done = d.downloaded
    assert 0 < part_done < SIZE, part_done
    print(f"  paused at {part_done/SIZE:.0%}")
    with served_lock:
        served["bytes"] = 0
    d2 = Download(f"{base}/file.bin?throttle=1", dest, connections=4, sha256=EXPECTED_SHA)
    status = d2.start()
    assert status == "done", status
    assert sha_of(dest) == EXPECTED_SHA
    with served_lock:
        second_run = served["bytes"]
    # probe reads 1 byte; resumed run must fetch clearly less than the full file
    assert second_run < SIZE * 0.85, second_run
    print(f"PASS resume: checksum OK, second run fetched {second_run/1048576:.2f} MB of {SIZE/1048576:.0f} MB")


def test_speed(base, tmp):
    dest1 = os.path.join(tmp, "single.bin")
    d1 = Download(f"{base}/file.bin?throttle=1", dest1, connections=1)
    t0 = time.time()
    assert d1.start() == "done"
    t_single = time.time() - t0

    dest8 = os.path.join(tmp, "multi.bin")
    d8 = Download(f"{base}/file.bin?throttle=1", dest8, connections=8)
    t0 = time.time()
    assert d8.start() == "done"
    t_multi = time.time() - t0

    assert sha_of(dest1) == EXPECTED_SHA and sha_of(dest8) == EXPECTED_SHA
    ratio = t_single / t_multi
    print(f"PASS speed: 1 conn {t_single:.1f}s vs 8 conn {t_multi:.1f}s = {ratio:.1f}x faster")
    assert ratio >= 2.0, ratio


def test_norange(base, tmp):
    dest = os.path.join(tmp, "norange.bin")
    d = Download(f"{base}/norange", dest, connections=8)
    status = d.start()
    assert status == "done", status
    assert sha_of(dest) == EXPECTED_SHA
    print("PASS no-range fallback: single stream, checksum OK")


def main():
    server, base = start_server()
    tmp = tempfile.mkdtemp(prefix="ydm-test-")
    print(f"test server {base}, tmp {tmp}")
    try:
        test_segmented(base, tmp)
        test_resume(base, tmp)
        test_speed(base, tmp)
        test_norange(base, tmp)
    finally:
        server.shutdown()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
