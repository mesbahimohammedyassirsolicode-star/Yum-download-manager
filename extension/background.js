// YDM background — captures browser downloads and hands them to the local YDM server.
'use strict';
if (typeof importScripts === 'function') { try { importScripts('logic.js'); } catch (e) {} }
var L = self.YDMLogic;

var SETTINGS_KEY = 'ydmSettings';
var pendingAsk = {};        // downloadId -> {url, filename, referer}
var suggestedNames = {};    // downloadId -> filename
var knownStatus = {};       // ydm item id -> status (for done notifications)
var streamsByTab = {};      // tabId -> [{url, kind, time}]
var knownSuggestions = {};  // suggestion id -> true (already notified)

function getSettings() {
  return chrome.storage.local.get(SETTINGS_KEY).then(function (r) {
    return Object.assign({}, L.DEFAULT_SETTINGS, r[SETTINGS_KEY] || {});
  });
}
function setSettings(patch) {
  return getSettings().then(function (s) {
    var next = Object.assign({}, s, patch || {});
    var obj = {}; obj[SETTINGS_KEY] = next;
    return chrome.storage.local.set(obj).then(function () { return next; });
  });
}

function serverFetch(path, body) {
  return getSettings().then(function (s) {
    var base = String(s.server || 'http://127.0.0.1:8765').replace(/\/+$/, '');
    var opts = { method: body ? 'POST' : 'GET', headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    return fetch(base + path, opts).then(function (r) {
      if (!r.ok) throw new Error('YDM server HTTP ' + r.status);
      return r.json();
    });
  });
}

function cookieHeader(url, settings) {
  if (!settings.sendCookies || !chrome.cookies) return Promise.resolve('');
  return chrome.cookies.getAll({ url: url }).then(function (cookies) {
    return (cookies || []).map(function (c) { return c.name + '=' + c.value; }).join('; ');
  }).catch(function () { return ''; });
}

function notify(title, message, buttons, id) {
  try {
    chrome.notifications.create(id || ('ydm-' + Date.now()), {
      type: 'basic', iconUrl: 'icons/icon128.png', title: title, message: message,
      buttons: buttons || []
    });
  } catch (e) {}
}

function sendToYDM(entry) {
  return getSettings().then(function (s) {
    return cookieHeader(entry.url, s).then(function (cookie) {
      return serverFetch('/api/add', {
        url: entry.url,
        filename: entry.filename || '',
        referer: entry.referer || '',
        cookie: cookie,
        connections: s.connections,
        quality: entry.quality || 'best'
      }).then(function (r) {
        notify('YDM', 'Download started: ' + ((r.item && r.item.filename) || entry.filename || entry.url));
        return true;
      });
    });
  }).catch(function () {
    notify('YDM is not running', 'Start YDM first: python ydm.py serve — the download stayed in the browser.');
    return false;
  });
}

function captureNow(downloadId, entry) {
  return sendToYDM(entry).then(function (ok) {
    if (ok) {
      chrome.downloads.cancel(downloadId).catch(function () {});
      chrome.downloads.erase({ id: downloadId }).catch(function () {});
    } else {
      chrome.downloads.resume(downloadId).catch(function () {});
    }
    return ok;
  });
}

function askUser(downloadId, entry) {
  pendingAsk[downloadId] = entry;
  notify('New download', 'Download it with YDM?\n' + (entry.filename || entry.url),
    [{ title: 'Download with YDM' }, { title: 'Keep in browser' }], 'ydm-ask-' + downloadId);
  setTimeout(function () {
    if (pendingAsk[downloadId]) {
      delete pendingAsk[downloadId];
      chrome.downloads.resume(downloadId).catch(function () {});
      chrome.notifications.clear('ydm-ask-' + downloadId);
    }
  }, 45000);
}

chrome.downloads.onDeterminingFilename.addListener(function (item, suggest) {
  if (item.filename) suggestedNames[item.id] = item.filename.split(/[\\/]/).pop();
  suggest();
});

chrome.downloads.onCreated.addListener(function (item) {
  if (!L.isCapturableUrl(item.url)) return;
  getSettings().then(function (s) {
    if (!s.enabled) return;
    chrome.downloads.pause(item.id).catch(function () {}).then(function () {
      return chrome.downloads.search({ id: item.id });
    }).then(function (found) {
      var it = (found && found[0]) || item;
      var filename = L.pickFilename(suggestedNames[item.id], it.filename, it.url);
      var decision = L.shouldCapture({
        url: it.url, filename: filename,
        fileSize: it.totalBytes > 0 ? it.totalBytes : (it.fileSize || 0),
        mime: it.mime || ''
      }, s);
      if (!decision.capture) {
        chrome.downloads.resume(item.id).catch(function () {});
        return;
      }
      var entry = { url: it.url, filename: filename, referer: it.referrer || '' };
      if (decision.ask) askUser(item.id, entry);
      else captureNow(item.id, entry);
    }).catch(function () {
      chrome.downloads.resume(item.id).catch(function () {});
    });
  });
});

chrome.notifications.onButtonClicked.addListener(function (notifId, buttonIndex) {
  var cm = /^ydm-clip-(.+)$/.exec(notifId);
  if (cm) {
    chrome.notifications.clear(notifId);
    serverFetch('/api/suggestions/' + cm[1] + '/' + (buttonIndex === 0 ? 'accept' : 'dismiss'), {})
      .then(function () { pollServer(); })
      .catch(function () {});
    return;
  }
  var m = /^ydm-ask-(\d+)$/.exec(notifId);
  if (!m) return;
  var id = Number(m[1]);
  var entry = pendingAsk[id];
  delete pendingAsk[id];
  chrome.notifications.clear(notifId);
  if (!entry) return;
  if (buttonIndex === 0) captureNow(id, entry);
  else chrome.downloads.resume(id).catch(function () {});
});

chrome.notifications.onClosed.addListener(function (notifId) {
  var m = /^ydm-ask-(\d+)$/.exec(notifId);
  if (!m) return;
  var id = Number(m[1]);
  if (pendingAsk[id]) {
    delete pendingAsk[id];
    chrome.downloads.resume(id).catch(function () {});
  }
});

// ---------- context menus ----------
function createMenus() {
  chrome.contextMenus.removeAll(function () {
    chrome.contextMenus.create({ id: 'ydm-link', title: 'Download with YDM', contexts: ['link'] });
    chrome.contextMenus.create({ id: 'ydm-media', title: 'Download this media with YDM', contexts: ['image', 'video', 'audio'] });
    chrome.contextMenus.create({ id: 'ydm-grab', title: 'Download all page links with YDM', contexts: ['page'] });
  });
}
chrome.runtime.onInstalled.addListener(createMenus);
chrome.runtime.onStartup.addListener(createMenus);

function collectLinksInPage() {
  var out = [];
  document.querySelectorAll('a[href]').forEach(function (a) {
    out.push({ url: a.href, text: (a.textContent || '').trim(), kind: 'link' });
  });
  document.querySelectorAll('video, audio').forEach(function (v) {
    var src = v.currentSrc || v.src;
    if (src) out.push({ url: src, text: document.title, kind: v.tagName.toLowerCase() });
    v.querySelectorAll('source').forEach(function (so) {
      if (so.src) out.push({ url: so.src, text: document.title, kind: v.tagName.toLowerCase() });
    });
  });
  return out;
}

function grabPage(tabId) {
  return chrome.scripting.executeScript({ target: { tabId: tabId }, func: collectLinksInPage })
    .then(function (res) {
      var links = (res && res[0] && res[0].result) || [];
      return getSettings().then(function (s) { return L.filterLinks(links, s); });
    });
}

chrome.contextMenus.onClicked.addListener(function (info, tab) {
  var referer = tab && tab.url ? tab.url : '';
  if (info.menuItemId === 'ydm-link' && info.linkUrl) {
    sendToYDM({ url: info.linkUrl, filename: L.filenameFromUrl(info.linkUrl), referer: referer });
  } else if (info.menuItemId === 'ydm-media' && info.srcUrl) {
    sendToYDM({ url: info.srcUrl, filename: L.filenameFromUrl(info.srcUrl), referer: referer });
  } else if (info.menuItemId === 'ydm-grab' && tab && tab.id) {
    grabPage(tab.id).then(function (links) {
      if (!links.length) { notify('YDM', 'No downloadable links found on this page.'); return; }
      var chain = Promise.resolve(0);
      links.forEach(function (l) {
        chain = chain.then(function (n) {
          return sendToYDM({ url: l.url, filename: L.filenameFromUrl(l.url), referer: referer })
            .then(function (ok) { return n + (ok ? 1 : 0); });
        });
      });
      chain.then(function (n) { notify('YDM', 'Sent ' + n + ' of ' + links.length + ' links to download.'); });
    }).catch(function () { notify('YDM', 'Could not read this page\'s links.'); });
  }
});

// ---------- stream detection (HLS/DASH via network) ----------
// Persisted in storage.session: MV3 service workers restart and would lose memory.
var streamsReady = (function () {
  var store = chrome.storage.session || chrome.storage.local;
  return store.get('ydmStreams').then(function (r) {
    streamsByTab = (r && r.ydmStreams) || {};
  }).catch(function () {});
})();
function saveStreams() {
  var store = chrome.storage.session || chrome.storage.local;
  store.set({ ydmStreams: streamsByTab }).catch(function () {});
}
if (chrome.webRequest && chrome.webRequest.onBeforeRequest) {
  chrome.webRequest.onBeforeRequest.addListener(function (details) {
    if (details.tabId < 0) return;
    var kind = L.streamKind(details.url);
    if (!kind || kind === 'file') return;
    streamsReady.then(function () {
      var list = streamsByTab[details.tabId] || (streamsByTab[details.tabId] = []);
      if (!list.some(function (s) { return s.url === details.url; })) {
        list.push({ url: details.url, kind: kind, time: Date.now() });
        if (list.length > 20) list.splice(0, list.length - 20);
        saveStreams();
      }
    });
  }, { urls: ['*://*/*.m3u8*', '*://*/*.mpd*'] });
}
chrome.tabs.onRemoved.addListener(function (tabId) { delete streamsByTab[tabId]; saveStreams(); });
chrome.tabs.onUpdated.addListener(function (tabId, change) {
  if (change.status === 'loading' && change.url) { delete streamsByTab[tabId]; saveStreams(); }
});

// ---------- badge + done notifications ----------
function pollServer() {
  serverFetch('/api/list').then(function (d) {
    var active = 0;
    (d.items || []).forEach(function (it) {
      if (it.status === 'downloading') active++;
      if (knownStatus[it.id] && knownStatus[it.id] !== 'done' && it.status === 'done') {
        notify('YDM — Download finished', it.filename);
      }
      knownStatus[it.id] = it.status;
    });
    chrome.action.setBadgeText({ text: active ? String(active) : '' }).catch(function () {});
    chrome.action.setBadgeBackgroundColor({ color: '#f0883e' }).catch(function () {});
    sayHello();
    pollSuggestions();
  }).catch(function () {
    chrome.action.setBadgeText({ text: '!' }).catch(function () {});
  });
}

function sayHello() {
  // Lets the first-run setup page know the extension is installed.
  serverFetch('/api/setup/extension-hello', { id: chrome.runtime.id }).catch(function () {});
}

function pollSuggestions() {
  getSettings().then(function (s) {
    if (s.clipboardNotify === false) return;
    return serverFetch('/api/suggestions').then(function (r) {
      var list = (r && r.suggestions) || [];
      var seen = {};
      list.forEach(function (sg) {
        seen[sg.id] = true;
        if (!knownSuggestions[sg.id]) {
          knownSuggestions[sg.id] = true;
          chrome.notifications.create('ydm-clip-' + sg.id, {
            type: 'basic', iconUrl: 'icons/icon128.png',
            title: 'Clipboard link',
            message: sg.filename + (sg.kind === 'hls' ? ' (HLS)' : ''),
            buttons: [{ title: 'Download with YDM' }, { title: 'Dismiss' }],
            requireInteraction: true
          });
        }
      });
      Object.keys(knownSuggestions).forEach(function (id) {
        if (!seen[id]) delete knownSuggestions[id];
      });
    }).catch(function () {});
  }).catch(function () {});
}
chrome.alarms.create('ydm-poll', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(function (a) { if (a.name === 'ydm-poll') pollServer(); });
pollServer();

// ---------- popup / options messages ----------
chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
  sayHello();
  var done = function (v) { sendResponse(v); };
  var fail = function (e) { sendResponse({ error: String(e && e.message || e) }); };
  if (!msg || !msg.type) return;
  if (msg.type === 'getSettings') { getSettings().then(done, fail); return true; }
  if (msg.type === 'setSettings') { setSettings(msg.patch).then(done, fail); return true; }
  if (msg.type === 'ping') { serverFetch('/api/ping').then(done, fail); return true; }
  if (msg.type === 'list') { serverFetch('/api/list').then(done, fail); return true; }
  if (msg.type === 'suggestions') { serverFetch('/api/suggestions').then(done, fail); return true; }
  if (msg.type === 'suggestionAction') {
    serverFetch('/api/suggestions/' + msg.id + '/' + msg.action, { quality: msg.quality || 'best' })
      .then(done, fail);
    return true;
  }
  if (msg.type === 'send') {
    sendToYDM({ url: msg.url, filename: msg.filename || '', referer: msg.referer || '', quality: msg.quality || 'best' })
      .then(function (ok) { done({ ok: ok }); }, fail);
    return true;
  }
  if (msg.type === 'getStreams') {
    var sTab = sender && sender.tab;
    var tabId = (sTab && sTab.url && !sTab.url.startsWith('chrome-extension://')
      && !sTab.url.startsWith('moz-extension://')) ? sTab.id : null;
    streamsReady.then(function () {
      if (tabId != null) { done({ streams: streamsByTab[tabId] || [] }); return; }
      return chrome.tabs.query({}).then(function (tabs) {
        var web = (tabs || []).filter(function (t) {
          return t.url && !t.url.startsWith('chrome-extension://') && !t.url.startsWith('moz-extension://');
        });
        web.sort(function (a, b) { return (b.active ? 1 : 0) - (a.active ? 1 : 0); });
        var pick = web.find(function (t) { return (streamsByTab[t.id] || []).length; }) || web[0];
        done({ streams: (pick && streamsByTab[pick.id]) || [], referer: (pick && pick.url) || '' });
      });
    }).catch(fail);
    return true;
  }
  if (msg.type === 'hlsInfo') {
    getSettings().then(function (s) {
      return cookieHeader(msg.url, s).then(function (cookie) {
        return serverFetch('/api/hls/info', { url: msg.url, referer: msg.referer || '', cookie: cookie });
      });
    }).then(done, fail);
    return true;
  }
  if (msg.type === 'action') {
    serverFetch('/api/' + msg.action, { id: msg.id }).then(done, fail);
    return true;
  }
  if (msg.type === 'grab') {
    chrome.tabs.query({ active: true, currentWindow: true }).then(function (tabs) {
      var tab = tabs && tabs[0];
      if (!tab) throw new Error('no tab');
      return grabPage(tab.id).then(function (links) {
        done({ links: links, referer: tab.url || '' });
      });
    }).catch(fail);
    return true;
  }
  if (msg.type === 'sendMany') {
    var chain = Promise.resolve(0);
    (msg.links || []).forEach(function (l) {
      chain = chain.then(function (n) {
        return sendToYDM({ url: l.url, filename: L.filenameFromUrl(l.url), referer: msg.referer || '' })
          .then(function (ok) { return n + (ok ? 1 : 0); });
      });
    });
    chain.then(function (n) { done({ sent: n }); }, fail);
    return true;
  }
});
