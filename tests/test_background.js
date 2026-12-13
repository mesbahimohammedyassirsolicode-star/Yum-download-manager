// Background capture-flow tests with a stubbed chrome.* API.
// Run: node tests/test_background.js
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const calls = { cancel: [], resume: [], erase: [], pause: [], fetch: [], notifications: [] };
const listeners = {};
let storedSettings = {};
const kvStore = {};

function listener(name) {
  return { addListener: function (fn) { listeners[name] = fn; } };
}

global.self = globalThis;
global.chrome = {
  storage: { local: {
    get: function (k) { const o = {}; o[k] = k === 'ydmSettings' ? storedSettings : kvStore[k]; return Promise.resolve(o); },
    set: function (o) { if ('ydmSettings' in o) storedSettings = o.ydmSettings; Object.assign(kvStore, o); return Promise.resolve(); }
  } },
  downloads: {
    onCreated: listener('onCreated'),
    onDeterminingFilename: listener('onDeterminingFilename'),
    pause: function (id) { calls.pause.push(id); return Promise.resolve(); },
    resume: function (id) { calls.resume.push(id); return Promise.resolve(); },
    cancel: function (id) { calls.cancel.push(id); return Promise.resolve(); },
    erase: function (q) { calls.erase.push(q.id); return Promise.resolve(); },
    search: function (q) {
      return Promise.resolve([{
        id: q.id, url: searchUrls[q.id], filename: 'file.zip',
        totalBytes: 2000000, mime: 'application/zip', referrer: 'https://example.com/page'
      }]);
    }
  },
  notifications: {
    create: function (id, opts) { calls.notifications.push({ id, opts }); },
    clear: function () {},
    onButtonClicked: listener('onButtonClicked'),
    onClosed: listener('onClosed')
  },
  contextMenus: {
    removeAll: function (cb) { cb && cb(); },
    create: function () {},
    onClicked: listener('menuClicked')
  },
  runtime: {
    onInstalled: listener('onInstalled'),
    onStartup: listener('onStartup'),
    onMessage: listener('onMessage'),
    openOptionsPage: function () {}
  },
  alarms: { create: function () {}, onAlarm: listener('onAlarm') },
  action: {
    setBadgeText: function () { return Promise.resolve(); },
    setBadgeBackgroundColor: function () { return Promise.resolve(); }
  },
  cookies: { getAll: function () { return Promise.resolve([{ name: 'session', value: 'abc123' }]); } },
  tabs: { query: function () { return Promise.resolve([{ id: 1, url: 'https://example.com/page' }]); }, create: function () {},
    onRemoved: listener('tabRemoved'), onUpdated: listener('tabUpdated') },
  webRequest: { onBeforeRequest: listener('onBeforeRequest') },
  scripting: { executeScript: function () { return Promise.resolve([{ result: [] }]); } }
};

const searchUrls = {};
let suggResponse = { suggestions: [{ id: '7', filename: 'clip.zip', kind: 'file', url: 'https://x.com/clip.zip' }] };
global.fetch = function (url, opts) {
  calls.fetch.push({ url, opts });
  let body = { ok: true };
  if (url.endsWith('/api/list')) body = { items: [] };
  if (url.endsWith('/api/suggestions')) body = suggResponse;
  if (url.endsWith('/api/add')) body = { ok: true, item: { filename: 'file.zip' } };
  if (url.endsWith('/api/hls/info')) body = { ok: true, info: { is_master: true, variants: [{ url: 'https://x.com/v720.m3u8', height: 720, bandwidth: 2500000 }] } };
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(body); } });
};

const extDir = path.join(__dirname, '..', 'extension');
eval(fs.readFileSync(path.join(extDir, 'logic.js'), 'utf8'));
eval(fs.readFileSync(path.join(extDir, 'background.js'), 'utf8'));

const tick = function () { return new Promise(function (r) { setTimeout(r, 30); }); };
let n = 0;
function ok(cond, name) { assert.ok(cond, name); n++; console.log('PASS', name); }

(async function () {
  await tick();

  // 1) auto capture: pause -> POST /api/add with cookie+referer -> cancel browser download
  searchUrls[7] = 'https://example.com/file.zip';
  listeners.onCreated({ id: 7, url: 'https://example.com/file.zip' });
  await tick(); await tick();
  ok(calls.pause.includes(7), 'auto: browser download paused first');
  const addCall = calls.fetch.find(function (c) { return c.url.endsWith('/api/add'); });
  ok(!!addCall, 'auto: sent to YDM /api/add');
  const sent = JSON.parse(addCall.opts.body);
  ok(sent.url === 'https://example.com/file.zip', 'auto: correct url');
  ok(sent.cookie.includes('session=abc123'), 'auto: cookie forwarded');
  ok(sent.referer === 'https://example.com/page', 'auto: referer forwarded');
  ok(calls.cancel.includes(7) && calls.erase.includes(7), 'auto: browser download cancelled+erased after YDM accepted');

  // 2) excluded domain: resume, no new /api/add
  storedSettings = { excludedDomains: 'bank.ma' };
  const addsBefore = calls.fetch.filter(function (c) { return c.url.endsWith('/api/add'); }).length;
  searchUrls[8] = 'https://bank.ma/statement.pdf';
  listeners.onCreated({ id: 8, url: 'https://bank.ma/statement.pdf' });
  await tick(); await tick();
  ok(calls.resume.includes(8), 'excluded: browser download resumed');
  ok(calls.fetch.filter(function (c) { return c.url.endsWith('/api/add'); }).length === addsBefore, 'excluded: nothing sent to YDM');

  // 3) ask mode: notification with buttons, button 0 captures
  storedSettings = { mode: 'ask' };
  searchUrls[9] = 'https://example.com/movie.mp4';
  listeners.onCreated({ id: 9, url: 'https://example.com/movie.mp4' });
  await tick(); await tick();
  const ask = calls.notifications.find(function (x) { return x.id === 'ydm-ask-9'; });
  ok(!!ask && ask.opts.buttons.length === 2, 'ask: notification with 2 buttons');
  ok(!calls.cancel.includes(9), 'ask: not captured before answer');
  listeners.onButtonClicked('ydm-ask-9', 0);
  await tick(); await tick();
  ok(calls.cancel.includes(9), 'ask: button "Download with YDM" captures');

  // 4) ask mode: button 1 keeps browser download
  searchUrls[10] = 'https://example.com/other.zip';
  listeners.onCreated({ id: 10, url: 'https://example.com/other.zip' });
  await tick(); await tick();
  listeners.onButtonClicked('ydm-ask-10', 1);
  await tick();
  ok(calls.resume.includes(10) && !calls.cancel.includes(10), 'ask: button "Keep in browser" resumes browser download');

  // 5) blob URLs never touched
  const pausesBefore = calls.pause.length;
  listeners.onCreated({ id: 11, url: 'blob:https://example.com/xyz' });
  await tick();
  ok(calls.pause.length === pausesBefore, 'blob: ignored completely');

  // 6) webRequest stream detection + getStreams + hlsInfo
  listeners.onBeforeRequest({ tabId: 5, url: 'https://cdn.x.com/live/master.m3u8?tok=1' });
  listeners.onBeforeRequest({ tabId: 5, url: 'https://cdn.x.com/live/master.m3u8?tok=1' });
  listeners.onBeforeRequest({ tabId: 5, url: 'https://cdn.x.com/movie.mp4' });
  let resp = null;
  listeners.onMessage({ type: 'getStreams' }, { tab: { id: 5, url: 'https://x.com/watch' } }, function (r) { resp = r; });
  await tick();
  ok(resp && resp.streams.length === 1 && resp.streams[0].kind === 'hls', 'streams: m3u8 detected once, mp4 ignored');
  listeners.onMessage({ type: 'hlsInfo', url: 'https://cdn.x.com/live/master.m3u8', referer: 'https://x.com/watch' }, {}, function (r) { resp = r; });
  await tick(); await tick();
  const infoCall = calls.fetch.find(function (c) { return c.url.endsWith('/api/hls/info'); });
  ok(!!infoCall && JSON.parse(infoCall.opts.body).cookie.includes('session=abc123'), 'hlsInfo: server asked with cookie');
  ok(resp && resp.info && resp.info.variants[0].height === 720, 'hlsInfo: variants returned to caller');
  listeners.tabRemoved(5);
  listeners.onMessage({ type: 'getStreams' }, { tab: { id: 5, url: 'https://x.com/watch' } }, function (r) { resp = r; });
  await tick();
  ok(resp && resp.streams.length === 0, 'streams: cleared when tab closes');

  // 7) send with quality reaches /api/add
  listeners.onMessage({ type: 'send', url: 'https://cdn.x.com/live/master.m3u8', quality: '360', filename: 'v.mp4', referer: 'https://x.com/watch' }, {}, function () {});
  await tick(); await tick();
  const qCall = calls.fetch.filter(function (c) { return c.url.endsWith('/api/add'); }).pop();
  ok(JSON.parse(qCall.opts.body).quality === '360', 'send: quality forwarded to YDM');

  // 8) clipboard suggestion notification + accept button
  const clipNotif = calls.notifications.find(function (x) { return x.id === 'ydm-clip-7'; });
  ok(!!clipNotif && clipNotif.opts.buttons.length === 2, 'clipboard: suggestion notification with buttons');
  listeners.onButtonClicked('ydm-clip-7', 0);
  await tick(); await tick();
  ok(calls.fetch.some(function (c) { return c.url.endsWith('/api/suggestions/7/accept'); }), 'clipboard: accept button posts accept');
  suggResponse = { suggestions: [{ id: '8', filename: 'other.zip', kind: 'file', url: 'https://x.com/other.zip' }] };
  listeners.onButtonClicked('ydm-clip-8', 1);
  await tick(); await tick();
  ok(calls.fetch.some(function (c) { return c.url.endsWith('/api/suggestions/8/dismiss'); }), 'clipboard: dismiss button posts dismiss');

  // 9) clipboardNotify off -> no new suggestion notifications
  storedSettings = { clipboardNotify: false };
  suggResponse = { suggestions: [{ id: '9', filename: 'quiet.zip', kind: 'file', url: 'https://x.com/quiet.zip' }] };
  listeners.onAlarm({ name: 'ydm-poll' });
  await tick(); await tick(); await tick();
  ok(!calls.notifications.some(function (x) { return x.id === 'ydm-clip-9'; }), 'clipboard: notify off suppresses notification');

  console.log('ALL ' + n + ' BACKGROUND TESTS PASSED');
  process.exit(0);
})().catch(function (e) { console.error(e); process.exit(1); });
