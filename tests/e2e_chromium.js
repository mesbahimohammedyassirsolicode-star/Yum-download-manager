'use strict';
// Real-Chromium end-to-end test. Needs: npm i playwright-core, a Chromium build (CHROME_PATH), ffmpeg.
// Covers: gated file capture (v0.2) + HLS overlay button with quality menu (v0.3).
const { chromium } = require('playwright-core');
const http = require('http');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const { spawn, execFileSync } = require('child_process');

const SIZE = 3 * 1024 * 1024;
const DATA = Buffer.alloc(SIZE);
for (let i = 0; i < SIZE; i++) DATA[i] = (i * 17 + 3) % 256;
const SHA = crypto.createHash('sha256').update(DATA).digest('hex');

const YDM_DIR = path.join(__dirname, '..');
const EXT_DIR = path.join(YDM_DIR, 'extension');
const CHROME = process.env.CHROME_PATH || path.join(os.homedir(), '.cache/ms-playwright/chromium-1148/chrome-linux/chrome');

function genHls(dir) {
  fs.mkdirSync(dir, { recursive: true });
  const src = path.join(dir, 'src.mp4');
  execFileSync('ffmpeg', ['-y', '-v', 'error',
    '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=8',
    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=8',
    '-c:v', 'libx264', '-preset', 'veryfast', '-c:a', 'aac', '-shortest', src]);
  for (const [name, scale, br] of [['v360', '640:360', '800k'], ['v720', '1280:720', '2500k']]) {
    execFileSync('ffmpeg', ['-y', '-v', 'error', '-i', src,
      '-vf', 'scale=' + scale, '-c:v', 'libx264', '-preset', 'veryfast', '-g', '60', '-sc_threshold', '0',
      '-b:v', br, '-c:a', 'aac', '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0',
      '-hls_segment_filename', path.join(dir, name + '_%03d.ts'),
      path.join(dir, name + '.m3u8')]);
  }
  fs.writeFileSync(path.join(dir, 'master.m3u8'),
    '#EXTM3U\n#EXT-X-VERSION:3\n' +
    '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401f,mp4a.40.2"\nv360.m3u8\n' +
    '#EXT-X-STREAM-INF:BANDWIDTH=2600000,RESOLUTION=1280x720,CODECS="avc1.640028,mp4a.40.2"\nv720.m3u8\n');
}

function fileServer(hlsDir) {
  return new Promise(resolve => {
    const srv = http.createServer((req, res) => {
      const urlPath = req.url.split('?')[0];
      if (urlPath === '/page.html') {
        res.writeHead(200, { 'Content-Type': 'text/html' });
        res.end('<html><body><a id="dl" href="/file.zip">Download file.zip</a></body></html>');
        return;
      }
      if (urlPath === '/watch.html') {
        res.writeHead(200, { 'Content-Type': 'text/html' });
        res.end('<html><head><title>Test Video</title></head><body>' +
          '<video id="v" width="640" height="360" controls src="/hls/master.m3u8"></video>' +
          '<script>fetch("/hls/master.m3u8").then(r=>r.text());</script></body></html>');
        return;
      }
      if (urlPath.startsWith('/hls/')) {
        const file = path.join(hlsDir, urlPath.slice(5));
        if (fs.existsSync(file)) {
          res.writeHead(200, { 'Content-Length': fs.statSync(file).size });
          res.end(fs.readFileSync(file));
          return;
        }
        res.writeHead(404); res.end(); return;
      }
      if (urlPath === '/plain.zip' || urlPath === '/plain2.zip') {
        const range = req.headers.range;
        if (req.method === 'HEAD') {
          res.writeHead(200, { 'Content-Length': SIZE, 'Accept-Ranges': 'bytes', ETag: '"e2e-plain"' });
          res.end(); return;
        }
        if (range) {
          const m = /bytes=(\d+)-(\d*)/.exec(range);
          const start = Number(m[1]); const end = m[2] ? Math.min(Number(m[2]), SIZE - 1) : SIZE - 1;
          const body = DATA.subarray(start, end + 1);
          res.writeHead(206, { 'Content-Range': `bytes ${start}-${end}/${SIZE}`, 'Content-Length': body.length, 'Accept-Ranges': 'bytes', ETag: '"e2e-plain"' });
          res.end(body); return;
        }
        res.writeHead(200, { 'Content-Length': SIZE, 'Accept-Ranges': 'bytes' });
        res.end(DATA); return;
      }
      if (urlPath === '/file.zip') {
        const cookie = req.headers.cookie || '';
        const referer = req.headers.referer || '';
        if (!cookie.includes('session=abc123') || !referer.includes('page.html')) {
          res.writeHead(403); res.end('gated'); return;
        }
        const range = req.headers.range;
        if (req.method === 'HEAD') {
          res.writeHead(200, { 'Content-Length': SIZE, 'Accept-Ranges': 'bytes', ETag: '"e2e-v1"' });
          res.end(); return;
        }
        if (range) {
          const m = /bytes=(\d+)-(\d*)/.exec(range);
          const start = Number(m[1]); const end = m[2] ? Math.min(Number(m[2]), SIZE - 1) : SIZE - 1;
          const body = DATA.subarray(start, end + 1);
          res.writeHead(206, {
            'Content-Range': `bytes ${start}-${end}/${SIZE}`,
            'Content-Length': body.length, 'Accept-Ranges': 'bytes', ETag: '"e2e-v1"'
          });
          res.end(body); return;
        }
        res.writeHead(200, { 'Content-Length': SIZE, 'Accept-Ranges': 'bytes' });
        res.end(DATA); return;
      }
      res.writeHead(404); res.end();
    });
    srv.listen(0, '127.0.0.1', () => resolve({ srv, port: srv.address().port }));
  });
}

async function api(pathname, body) {
  const r = await fetch('http://127.0.0.1:8797' + pathname, {
    method: body ? 'POST' : 'GET',
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined
  });
  return r.json();
}

async function waitItem(pred, timeoutMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const list = await api('/api/list');
    const item = (list.items || []).find(pred);
    if (item && item.status === 'done') return item;
    if (item && item.status === 'error') throw new Error('YDM item error: ' + item.error);
    await new Promise(r => setTimeout(r, 400));
  }
  throw new Error('YDM item never finished');
}

(async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ydm-e2e3-'));
  const hlsDir = path.join(tmp, 'hls');
  genHls(hlsDir);
  console.log('generated HLS test stream (360p + 720p)');
  const { srv, port } = await fileServer(hlsDir);
  const dlDir = path.join(tmp, 'downloads');
  const clipFile = path.join(tmp, 'clip.txt');
  fs.writeFileSync(clipFile, '');
  const ydm = spawn('python3', ['ydm.py', 'serve', '--port', '8797', '--dir', dlDir],
    { cwd: YDM_DIR, env: { ...process.env, YDM_CLIPBOARD_FILE: clipFile, YDM_SETUP_NO_LAUNCH: '1' } });
  const userData = path.join(tmp, 'profile');
  let context;
  try {
    for (let i = 0; i < 50; i++) {
      try { const p = await api('/api/ping'); if (p.ok) break; } catch (e) {}
      await new Promise(r => setTimeout(r, 200));
    }
    console.log('YDM server up');

    context = await chromium.launchPersistentContext(userData, {
      executablePath: CHROME,
      headless: false,
      args: ['--headless=new', '--no-sandbox',
        `--disable-extensions-except=${EXT_DIR}`, `--load-extension=${EXT_DIR}`]
    });
    let sw = context.serviceWorkers()[0];
    if (!sw) sw = await context.waitForEvent('serviceworker', { timeout: 15000 });
    const extId = new URL(sw.url()).host;
    console.log('PASS extension loaded, id=' + extId);
    await sw.evaluate(() => chrome.storage.local.set({ ydmSettings: { server: 'http://127.0.0.1:8797' } }));

    // --- v0.2: gated file capture ---
    await context.addCookies([{ name: 'session', value: 'abc123', domain: '127.0.0.1', path: '/' }]);
    const page = await context.newPage();
    await page.goto(`http://127.0.0.1:${port}/page.html`);
    await page.click('#dl');
    const zipItem = await waitItem(i => i.filename === 'file.zip', 30000);
    const hash = crypto.createHash('sha256').update(fs.readFileSync(zipItem.dest)).digest('hex');
    if (hash !== SHA) throw new Error('zip checksum mismatch');
    console.log('PASS gated file capture -> YDM done, checksum matches');

    // --- v0.3: HLS overlay button + quality menu ---
    await page.goto(`http://127.0.0.1:${port}/watch.html`);
    await page.waitForSelector('.ydm-btn', { state: 'visible', timeout: 20000 });
    console.log('PASS overlay button appeared over the video');
    await page.click('.ydm-btn');
    await page.waitForSelector('.ydm-menu button:text("360p")', { timeout: 20000 });
    console.log('PASS quality menu listed 360p/720p from /api/hls/info');
    await page.click('.ydm-menu button:text("360p")');
    const hlsItem = await waitItem(i => i.kind === 'hls', 60000);
    const probeOut = execFileSync('ffprobe', ['-v', 'error', '-show_entries',
      'stream=codec_type,height:format=duration', '-of', 'json', hlsItem.dest], { encoding: 'utf8' });
    const info = JSON.parse(probeOut);
    const vstream = info.streams.find(s => s.codec_type === 'video');
    if (!vstream || vstream.height !== 360) throw new Error('expected 360p, got ' + JSON.stringify(info.streams));
    if (Math.abs(parseFloat(info.format.duration) - 8) > 1.5) throw new Error('duration off: ' + info.format.duration);
    console.log(`PASS overlay 360p click -> YDM HLS done: ${hlsItem.filename}, 360p, ${parseFloat(info.format.duration).toFixed(1)}s`);

    // --- popup streams section ---
    const popup = await context.newPage();
    await popup.goto(`chrome-extension://${extId}/popup.html`);
    try {
      await popup.waitForSelector('#dot.ok', { timeout: 20000 });
    } catch (e) {
      await popup.reload();
      await popup.waitForSelector('#dot.ok', { timeout: 20000 });
    }
    await page.bringToFront();
    await popup.reload();
    let streamsText = '';
    for (let i = 0; i < 40; i++) {
      streamsText = await popup.locator('#streams').textContent().catch(() => '');
      if (streamsText.includes('master.m3u8')) break;
      await new Promise(r => setTimeout(r, 400));
    }
    if (!streamsText.includes('master.m3u8')) throw new Error('popup streams missing master.m3u8: ' + streamsText);
    console.log('PASS popup lists the detected HLS stream');

    // --- v0.4: clipboard suggestion in popup ---
    fs.writeFileSync(clipFile, `copy this http://127.0.0.1:${port}/plain.zip please`);
    let suggText = '';
    for (let i = 0; i < 40; i++) {
      suggText = await popup.locator('#suggList').textContent().catch(() => '');
      if (suggText.includes('plain.zip')) break;
      await new Promise(r => setTimeout(r, 400));
    }
    if (!suggText.includes('plain.zip')) throw new Error('popup suggestion missing: ' + suggText);
    console.log('PASS clipboard URL surfaced as popup suggestion');
    await popup.click('#suggList button[data-act="accept"]');
    const clipItem = await waitItem(i => i.filename === 'plain.zip', 30000);
    const clipHash = crypto.createHash('sha256').update(fs.readFileSync(clipItem.dest)).digest('hex');
    if (clipHash !== SHA) throw new Error('clipboard download checksum mismatch');
    console.log('PASS popup accept -> YDM download done, checksum matches');

    // --- v0.4: clipboard banner in web UI ---
    fs.writeFileSync(clipFile, `http://127.0.0.1:${port}/plain2.zip`);
    let suggSeen = false;
    for (let i = 0; i < 40; i++) {
      const r = await api('/api/suggestions');
      if ((r.suggestions || []).some(s => s.filename === 'plain2.zip')) { suggSeen = true; break; }
      await new Promise(r2 => setTimeout(r2, 400));
    }
    if (!suggSeen) throw new Error('server never created plain2.zip suggestion');
    page.on('pageerror', e => console.log('PAGEERROR:', e.message));
    await page.goto('http://127.0.0.1:8797/');
    await page.waitForSelector('#sugg >> text=plain2.zip', { timeout: 20000 });
    console.log('PASS web UI clipboard banner appeared');
    await page.click('#sugg button[data-sact="accept"]');
    await waitItem(i => i.filename === 'plain2.zip', 30000);
    console.log('PASS web UI accept -> download done');

    // --- v0.8: Command Center UI ---
    await page.waitForSelector('#tp', { timeout: 10000 });
    await page.fill('#url', 'http://127.0.0.1:' + port + '/plain.zip');
    await page.click('#addBtn');
    await waitItem(i => i.filename === 'plain.zip' && i.status === 'done', 30000);
    console.log('PASS Command Center: add via RUN -> done');
    const bigSpeed = await page.locator('#bigSpeed').textContent();
    if (!bigSpeed) throw new Error('throughput readout missing');
    console.log('PASS Command Center: throughput graph + readout present');

    // --- v0.7: first-run setup page ---
    await page.goto('http://127.0.0.1:8797/setup');
    await page.waitForSelector('#bc-chrome', { timeout: 15000 });
    await page.click('#bc-edge');
    await page.waitForSelector('#steps >> text=Load unpacked', { timeout: 15000 });
    console.log('PASS setup page: browser cards + guided steps');
    let connected = false;
    for (let i = 0; i < 25; i++) {
      const t = await page.locator('#status').textContent();
      if (t.includes('Extension connected')) { connected = true; break; }
      await new Promise(r => setTimeout(r, 600));
    }
    if (!connected) throw new Error('setup status never showed Extension connected');
    console.log('PASS setup page detects the installed extension');
    console.log('ALL E2E TESTS PASSED');
  } finally {
    if (context) await context.close().catch(() => {});
    ydm.kill();
    srv.close();
  }
  process.exit(0);
})().catch(e => { console.error('E2E FAILED:', e.message); process.exit(1); });
