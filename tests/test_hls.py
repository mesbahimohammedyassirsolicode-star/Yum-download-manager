"""HLS tests: AES vectors, playlist parsing, ffmpeg-generated streams end to end."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hls  # noqa: E402
from hls import HLSDownload, parse_playlist, choose_variant  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kw)
    if r.returncode != 0:
        raise AssertionError(f"command failed: {' '.join(cmd)}\n{r.stderr[-1500:]}")
    return r


def probe(path):
    r = run(["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height:format=duration",
             "-of", "json", path])
    return json.loads(r.stdout)


def decode_ok(path):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"],
                       capture_output=True, text=True, timeout=300)
    return r.returncode == 0


# ---------------------------------------------------------------- unit
def test_aes():
    key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    ct = bytes.fromhex(
        "7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b273bed6b8e3c1743b7116e69e222295163ff1caa1681fac09120eca307586e1a7")
    pt = hls._aes_cbc_decrypt_pure(ct, key, iv)
    expected = bytes.fromhex(
        "6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e5130c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710")
    assert pt == expected
    print("PASS AES-128-CBC vs NIST SP 800-38A vector")
    if shutil.which("openssl"):
        data = os.urandom(300000)
        tmp = tempfile.mkdtemp()
        p, c = os.path.join(tmp, "p.bin"), os.path.join(tmp, "c.bin")
        open(p, "wb").write(data)
        run(["openssl", "enc", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex(), "-in", p, "-out", c])
        assert hls.aes_cbc_decrypt(open(c, "rb").read(), key, iv) == data
        print("PASS AES roundtrip vs openssl (300KB, PKCS7 stripped)")


def test_parse():
    master = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud"
v360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud"
v720.m3u8
"""
    pl = parse_playlist(master, "https://x.com/live/master.m3u8")
    assert pl["is_master"] and len(pl["variants"]) == 2
    assert pl["audio"]["aud"][0]["url"] == "https://x.com/live/audio.m3u8"
    assert choose_variant(pl["variants"], "best")["height"] == 720
    assert choose_variant(pl["variants"], 360)["height"] == 360
    assert choose_variant(pl["variants"], "worst")["height"] == 360
    print("PASS master parse + variant choice (best/360/worst)")

    media = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:42
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x0000000000000000000000000000002a
#EXTINF:6.0,
seg42.ts
#EXT-X-BYTERANGE:1000@5000
#EXTINF:5.5,
big.ts
#EXT-X-BYTERANGE:1000
#EXTINF:5.5,
big.ts
#EXT-X-ENDLIST
"""
    m = parse_playlist(media, "https://x.com/live/v.m3u8")
    assert not m["is_live"] and len(m["segments"]) == 3
    assert m["segments"][0]["sequence"] == 42
    assert m["segments"][0]["key"]["iv"] == (42).to_bytes(16, "big")
    assert m["segments"][1]["byterange"] == (1000, 5000)
    assert m["segments"][2]["byterange"] == (1000, 6000)
    assert abs(m["total_duration"] - 17.0) < 0.01
    print("PASS media parse (key/IV/sequence/byterange chaining)")

    fmp4 = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.0,
seg1.m4s
#EXTINF:4.0,
seg2.m4s
#EXT-X-ENDLIST
"""
    f = parse_playlist(fmp4, "https://x.com/f/v.m3u8")
    assert f["segments"][0]["map"]["url"] == "https://x.com/f/init.mp4"
    print("PASS fMP4 EXT-X-MAP parse")

    for bad, why in [
        ('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n', "SAMPLE-AES"),
        ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k",KEYFORMAT="com.widevine"\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n', "Widevine"),
    ]:
        try:
            parse_playlist(bad, "https://x.com/a.m3u8")
            raise AssertionError(f"{why} not refused")
        except hls.DownloadError:
            pass
    print("PASS DRM streams refused (SAMPLE-AES, Widevine KEYFORMAT)")


# ---------------------------------------------------------------- integration
class FileServer:
    def __init__(self, root, delay=0.0):
        self.root = root
        self.delay = delay
        self.counts = {}
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                path = os.path.join(outer.root, self.path.lstrip("/").split("?")[0])
                with outer.lock:
                    outer.counts[self.path] = outer.counts.get(self.path, 0) + 1
                if outer.delay:
                    time.sleep(outer.delay)
                if not os.path.isfile(path):
                    self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
                data = open(path, "rb").read()
                rh = self.headers.get("Range")
                if rh:
                    m = re.match(r"bytes=(\d+)-(\d*)", rh)
                    start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else len(data) - 1
                    end = min(end, len(data) - 1)
                    body = data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers(); self.wfile.write(body); return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def stop(self):
        self.srv.shutdown()


def gen_source(tmp):
    src = os.path.join(tmp, "src.mp4")
    run(["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=12",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
         "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-shortest", src])
    return src


def gen_variant_hls(src, outdir):
    os.makedirs(outdir, exist_ok=True)
    for name, scale, br in (("v360", "640:360", "800k"), ("v720", "1280:720", "2500k")):
        run(["ffmpeg", "-y", "-v", "error", "-i", src,
             "-vf", f"scale={scale}", "-c:v", "libx264", "-preset", "veryfast",
             "-g", "60", "-sc_threshold", "0",
             "-b:v", br, "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
             "-hls_segment_filename", os.path.join(outdir, f"{name}_%03d.ts"),
             os.path.join(outdir, f"{name}.m3u8")])
    master = ("#EXTM3U\n#EXT-X-VERSION:3\n"
              '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401f,mp4a.40.2"\nv360.m3u8\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=2600000,RESOLUTION=1280x720,CODECS="avc1.640028,mp4a.40.2"\nv720.m3u8\n')
    open(os.path.join(outdir, "master.m3u8"), "w").write(master)


def gen_encrypted_hls(src, outdir):
    os.makedirs(outdir, exist_ok=True)
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    keyfile = os.path.join(outdir, "key.bin")
    open(keyfile, "wb").write(key)
    iv = "00000000000000000000000000000001"
    info = os.path.join(outdir, "keyinfo.txt")
    open(info, "w").write(f"key.bin\n{keyfile}\n{iv}\n")
    run(["ffmpeg", "-y", "-v", "error", "-i", src,
         "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "veryfast",
         "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
         "-hls_key_info_file", info,
         "-hls_segment_filename", os.path.join(outdir, "enc_%03d.ts"),
         os.path.join(outdir, "enc.m3u8")])


def gen_fmp4_hls(src, outdir):
    os.makedirs(outdir, exist_ok=True)
    run(["ffmpeg", "-y", "-v", "error", "-i", src,
         "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "veryfast",
         "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_segment_type", "fmp4",
         "-hls_fmp4_init_filename", "init.mp4",
         "-hls_segment_filename", "f_%03d.m4s",
         "fmp4.m3u8"], cwd=outdir)


def gen_separate_audio_hls(src, outdir):
    os.makedirs(outdir, exist_ok=True)
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v",
         "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "veryfast",
         "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
         "-hls_segment_filename", os.path.join(outdir, "vo_%03d.ts"),
         os.path.join(outdir, "video.m3u8")])
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:a",
         "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
         "-hls_segment_filename", os.path.join(outdir, "ao_%03d.ts"),
         os.path.join(outdir, "audio.m3u8")])
    master = ("#EXTM3U\n#EXT-X-VERSION:3\n"
              '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,URI="audio.m3u8"\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud"\nvideo.m3u8\n')
    open(os.path.join(outdir, "master.m3u8"), "w").write(master)


def height_of(info):
    for s in info["streams"]:
        if s["codec_type"] == "video":
            return s.get("height")
    return None


def test_integration():
    tmp = tempfile.mkdtemp(prefix="ydm-hls-")
    src = gen_source(tmp)
    print("generated 12s source video")

    # plain multi-variant
    d1 = os.path.join(tmp, "plain"); gen_variant_hls(src, d1)
    srv = FileServer(d1)
    try:
        out = os.path.join(tmp, "best.mp4")
        dl = HLSDownload(f"{srv.base}/master.m3u8", out, connections=4, quality="best")
        assert dl.start() == "done"
        info = probe(dl.dest)
        assert height_of(info) == 720, info
        assert abs(float(info["format"]["duration"]) - 12) < 1.5
        assert decode_ok(dl.dest)
        print(f"PASS HLS best variant: 720p, {float(info['format']['duration']):.1f}s, decodes clean")

        out2 = os.path.join(tmp, "q360.mp4")
        dl2 = HLSDownload(f"{srv.base}/master.m3u8", out2, connections=4, quality=360)
        assert dl2.start() == "done"
        assert height_of(probe(dl2.dest)) == 360
        print("PASS HLS quality=360 picks 360p variant")
    finally:
        srv.stop()

    # resume: delayed segments, pause, resume without refetching done segments
    srv = FileServer(d1, delay=0.8)
    try:
        out3 = os.path.join(tmp, "resume.mp4")
        dl3 = HLSDownload(f"{srv.base}/v720.m3u8", out3, connections=2)
        t = threading.Thread(target=dl3.start, daemon=True); t.start()
        for _ in range(100):
            if dl3.progress >= 0.15:
                break
            time.sleep(0.1)
        dl3.pause(); t.join(timeout=15)
        assert dl3.status == "paused", dl3.status
        done_before = dict(srv.counts)
        dl4 = HLSDownload(f"{srv.base}/v720.m3u8", out3, connections=4)
        assert dl4.start() == "done"
        assert decode_ok(dl4.dest)
        refetched = [p for p, c in srv.counts.items()
                     if p.endswith(".ts") and c > done_before.get(p, 0) and done_before.get(p, 0) > 0]
        print(f"PASS HLS resume: paused mid-stream, completed, refetched={len(refetched)} segments")
        assert len(refetched) <= 2, refetched  # only in-flight segments may repeat
    finally:
        srv.stop()

    # AES-128 encrypted
    d2 = os.path.join(tmp, "enc"); gen_encrypted_hls(src, d2)
    srv = FileServer(d2)
    try:
        out4 = os.path.join(tmp, "enc.mp4")
        dl5 = HLSDownload(f"{srv.base}/enc.m3u8", out4, connections=4)
        assert dl5.start() == "done"
        info = probe(dl5.dest)
        assert height_of(info) == 360 and decode_ok(dl5.dest)
        print("PASS AES-128 HLS: decrypted, remuxed, decodes clean")
    finally:
        srv.stop()

    # fMP4
    d3 = os.path.join(tmp, "fmp4"); gen_fmp4_hls(src, d3)
    srv = FileServer(d3)
    try:
        out5 = os.path.join(tmp, "fmp4.mp4")
        dl6 = HLSDownload(f"{srv.base}/fmp4.m3u8", out5, connections=4)
        assert dl6.start() == "done" and dl6.dest.endswith(".mp4")
        assert decode_ok(dl6.dest)
        print("PASS fMP4 HLS (EXT-X-MAP): assembled MP4 decodes clean")
    finally:
        srv.stop()

    # separate audio rendition
    d4 = os.path.join(tmp, "sepaudio"); gen_separate_audio_hls(src, d4)
    srv = FileServer(d4)
    try:
        out6 = os.path.join(tmp, "sepaudio.mp4")
        dl7 = HLSDownload(f"{srv.base}/master.m3u8", out6, connections=4)
        assert dl7.start() == "done"
        kinds = {s["codec_type"] for s in probe(dl7.dest)["streams"]}
        assert kinds == {"video", "audio"}, kinds
        assert decode_ok(dl7.dest)
        print("PASS separate audio rendition: muxed video+audio MP4")
    finally:
        srv.stop()


def main():
    test_aes()
    test_parse()
    if HAVE_FFMPEG:
        test_integration()
    else:
        print("SKIP integration (ffmpeg missing)")
    print("ALL HLS TESTS PASSED")


if __name__ == "__main__":
    main()
