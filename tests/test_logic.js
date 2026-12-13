// Logic unit tests — run: node tests/test_logic.js
'use strict';
const assert = require('assert');
const L = require('../extension/logic.js');

let n = 0;
function ok(cond, name) { assert.ok(cond, name); n++; console.log('PASS', name); }

// isCapturableUrl
ok(L.isCapturableUrl('https://example.com/a.zip'), 'https capturable');
ok(L.isCapturableUrl('http://example.com/a.zip'), 'http capturable');
ok(!L.isCapturableUrl('blob:https://example.com/123'), 'blob skipped');
ok(!L.isCapturableUrl('data:text/plain;base64,SGk='), 'data skipped');
ok(!L.isCapturableUrl('chrome://extensions'), 'chrome skipped');

// shouldCapture basics
ok(L.shouldCapture({ url: 'https://x.com/f.zip', filename: 'f.zip', fileSize: 1000 }, {}).capture, 'zip captured');
ok(!L.shouldCapture({ url: 'https://x.com/f.zip' }, { enabled: false }).capture, 'disabled blocks');
ok(!L.shouldCapture({ url: 'https://x.com/page.html', filename: 'page.html' }, {}).capture, 'html skipped');
ok(L.shouldCapture({ url: 'https://x.com/f.zip' }, { mode: 'ask' }).ask === true, 'ask mode flag');
ok(L.shouldCapture({ url: 'https://x.com/f.zip' }, { mode: 'auto' }).ask === false, 'auto mode flag');

// extension filter
ok(L.shouldCapture({ url: 'https://x.com/f.mp4', filename: 'f.mp4' }, { captureExts: 'mp4, zip' }).capture, 'ext allowlist hit');
ok(!L.shouldCapture({ url: 'https://x.com/f.pdf', filename: 'f.pdf' }, { captureExts: 'mp4,zip' }).capture, 'ext allowlist miss');

// min size
ok(!L.shouldCapture({ url: 'https://x.com/f.zip', fileSize: 500000 }, { minSizeMB: 1 }).capture, 'too small skipped');
ok(L.shouldCapture({ url: 'https://x.com/f.zip', fileSize: 5000000 }, { minSizeMB: 1 }).capture, 'big enough captured');
ok(L.shouldCapture({ url: 'https://x.com/f.zip', fileSize: 0 }, { minSizeMB: 1 }).capture, 'unknown size captured');

// excluded domains incl. subdomains
ok(!L.shouldCapture({ url: 'https://bank.ma/f.pdf' }, { excludedDomains: 'bank.ma' }).capture, 'excluded domain');
ok(!L.shouldCapture({ url: 'https://secure.bank.ma/f.pdf' }, { excludedDomains: 'bank.ma' }).capture, 'excluded subdomain');
ok(L.shouldCapture({ url: 'https://notbank.ma/f.pdf' }, { excludedDomains: 'bank.ma' }).capture, 'similar domain allowed');

// filename / ext helpers
ok(L.filenameFromUrl('https://x.com/a/b/My%20File.zip?dl=1') === 'My File.zip', 'filename decoded');
ok(L.extOf('https://x.com/f.TAR.GZ?x=1') === 'gz', 'ext lowercased');
ok(L.pickFilename('0d13402e-6509-430e-8808-9c9e248d333b', '', 'https://x.com/file.zip') === 'file.zip', 'GUID temp name replaced by URL name');
ok(L.pickFilename('real name.pdf', 'x.zip', 'https://x.com/x.zip') === 'real name.pdf', 'suggested name wins');
ok(L.pickFilename('', 'C:\\Users\\a\\Downloads\\setup.exe', 'https://x.com/dl') === 'setup.exe', 'search path basename used');

// filterLinks: dedupe, ext filter, media kept, excluded dropped
const links = L.filterLinks([
  { url: 'https://x.com/a.zip', text: 'A', kind: 'link' },
  { url: 'https://x.com/a.zip', text: 'dup', kind: 'link' },
  { url: 'https://x.com/about', text: 'About', kind: 'link' },
  { url: 'https://cdn.x.com/v.mp4', text: 'v', kind: 'video' },
  { url: 'blob:https://x.com/1', text: 'b', kind: 'video' },
  { url: 'https://bank.ma/s.pdf', text: 's', kind: 'link' },
  { url: 'https://x.com/pic.png', text: 'p', kind: 'link' }
], { excludedDomains: 'bank.ma' });
ok(links.length === 3, 'filterLinks keeps zip+video+png, drops dup/about/blob/excluded');
ok(links[0].ext === 'zip' && links[1].kind === 'video', 'filterLinks metadata');

// HLS / stream helpers
ok(L.isHlsUrl('https://x.com/live/master.m3u8?tok=1'), 'hls url detected');
ok(!L.isHlsUrl('https://x.com/file.mp4'), 'mp4 not hls');
ok(L.streamKind('https://x.com/a.m3u8') === 'hls', 'streamKind hls');
ok(L.streamKind('https://x.com/a.mpd') === 'dash', 'streamKind dash');
ok(L.streamKind('https://x.com/a.mp4') === 'file', 'streamKind file');
ok(L.streamKind('blob:https://x.com/1') === null, 'streamKind blob null');
ok(L.pickStreamForVideo('https://x.com/v.mp4', []).kind === 'file', 'pick: direct mp4');
ok(L.pickStreamForVideo('blob:https://x.com/9', [
  { url: 'https://x.com/a.mpd', kind: 'dash' }, { url: 'https://x.com/m.m3u8', kind: 'hls' }
]).kind === 'hls', 'pick: blob falls back to detected HLS');
ok(L.pickStreamForVideo('', []) === null, 'pick: nothing -> null');
ok(L.titleFilename('My: Video/2026?', 'mp4') === 'My Video 2026.mp4', 'title filename sanitized');

console.log('ALL ' + n + ' LOGIC TESTS PASSED');
