// YDM shared logic — pure functions, unit-tested in Node.
(function (root) {
  'use strict';

  var DEFAULT_SETTINGS = {
    enabled: true,
    mode: 'auto',               // 'auto' | 'ask'
    server: 'http://127.0.0.1:8765',
    connections: 8,
    minSizeMB: 0,               // 0 = capture any size
    captureExts: '',            // empty = all; else comma list like "zip,mp4,pdf"
    excludedDomains: '',        // comma list, e.g. "example.com, bank.ma"
    sendCookies: true,
    overlay: true,              // download button over videos
    clipboardNotify: true       // notify when YDM spots a clipboard URL
  };

  var GRAB_EXTS = ['zip','rar','7z','tar','gz','bz2','xz','iso','exe','msi','apk','dmg','deb','rpm',
    'mp4','mkv','avi','mov','webm','wmv','flv','m4v','mp3','flac','wav','ogg','m4a','aac',
    'pdf','doc','docx','xls','xlsx','ppt','pptx','csv','epub','jpg','jpeg','png','gif','webp','svg'];

  function hostnameOf(url) {
    try { return new URL(url).hostname.toLowerCase(); } catch (e) { return ''; }
  }

  function isCapturableUrl(url) {
    if (!url || typeof url !== 'string') return false;
    return /^https?:\/\//i.test(url);
  }

  function extOf(nameOrUrl) {
    if (!nameOrUrl) return '';
    var clean = String(nameOrUrl).split(/[?#]/)[0];
    var base = clean.split('/').pop() || '';
    var dot = base.lastIndexOf('.');
    if (dot <= 0) return '';
    return base.slice(dot + 1).toLowerCase();
  }

  function filenameFromUrl(url) {
    try {
      var path = new URL(url).pathname;
      var name = decodeURIComponent(path.split('/').filter(Boolean).pop() || '');
      return name || 'download';
    } catch (e) { return 'download'; }
  }

  var GUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

  // Chrome sometimes reports a GUID temp name before the real filename is known.
  function pickFilename(suggested, searchName, url) {
    var candidates = [suggested, searchName, filenameFromUrl(url)];
    for (var i = 0; i < candidates.length; i++) {
      var c = String(candidates[i] || '').split(/[\\/]/).pop().trim();
      if (c && !GUID_RE.test(c) && extOf(c)) return c;
    }
    for (var j = 0; j < candidates.length; j++) {
      var d = String(candidates[j] || '').split(/[\\/]/).pop().trim();
      if (d && !GUID_RE.test(d)) return d;
    }
    return 'download';
  }

  function parseList(text) {
    return String(text || '').split(/[,\n]/).map(function (s) {
      return s.trim().toLowerCase().replace(/^\./, '');
    }).filter(Boolean);
  }

  function domainExcluded(hostname, excludedDomains) {
    var list = parseList(excludedDomains);
    return list.some(function (d) {
      return hostname === d || hostname.endsWith('.' + d);
    });
  }

  // item: {url, filename, fileSize, mime}
  function shouldCapture(item, settings) {
    var s = Object.assign({}, DEFAULT_SETTINGS, settings || {});
    if (!s.enabled) return { capture: false, reason: 'disabled' };
    if (!isCapturableUrl(item && item.url)) return { capture: false, reason: 'url' };
    var host = hostnameOf(item.url);
    if (domainExcluded(host, s.excludedDomains)) return { capture: false, reason: 'excluded-domain' };
    var ext = extOf(item.filename || item.url);
    if (ext === 'html' || ext === 'htm') return { capture: false, reason: 'html' };
    var allowed = parseList(s.captureExts);
    if (allowed.length && allowed.indexOf(ext) === -1) return { capture: false, reason: 'ext' };
    var minBytes = (Number(s.minSizeMB) || 0) * 1024 * 1024;
    if (minBytes > 0 && item.fileSize > 0 && item.fileSize < minBytes) {
      return { capture: false, reason: 'too-small' };
    }
    return { capture: true, ask: s.mode === 'ask', reason: 'ok' };
  }

  function isHlsUrl(url) {
    try { return new URL(url).pathname.toLowerCase().endsWith('.m3u8'); } catch (e) { return false; }
  }

  function isDashUrl(url) {
    try { return new URL(url).pathname.toLowerCase().endsWith('.mpd'); } catch (e) { return false; }
  }

  var MEDIA_EXTS = ['mp4', 'webm', 'mov', 'm4v', 'mkv', 'mp3', 'm4a', 'ogg', 'wav'];

  function streamKind(url) {
    if (!isCapturableUrl(url)) return null;
    if (isHlsUrl(url)) return 'hls';
    if (isDashUrl(url)) return 'dash';
    if (MEDIA_EXTS.indexOf(extOf(url)) >= 0) return 'file';
    return null;
  }

  // Decide what the overlay button should download for a <video>.
  // videoSrc: currentSrc/src; streams: webRequest-detected [{url, kind, time}]
  function pickStreamForVideo(videoSrc, streams) {
    var kind = streamKind(videoSrc);
    if (kind) return { url: videoSrc, kind: kind };
    var list = (streams || []).filter(function (s) { return s && streamKind(s.url); });
    var hls = list.filter(function (s) { return streamKind(s.url) === 'hls'; });
    if (hls.length) return { url: hls[hls.length - 1].url, kind: 'hls' };
    var dash = list.filter(function (s) { return streamKind(s.url) === 'dash'; });
    if (dash.length) return { url: dash[dash.length - 1].url, kind: 'dash' };
    if (list.length) return { url: list[list.length - 1].url, kind: streamKind(list[list.length - 1].url) };
    return null;
  }

  function titleFilename(title, ext) {
    var name = String(title || 'video').replace(/[\\/:*?"<>|]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 80);
    return (name || 'video') + '.' + (ext || 'mp4');
  }

  // links: [{url, text, kind}] -> deduped, downloadable-looking links
  function filterLinks(links, settings) {
    var s = Object.assign({}, DEFAULT_SETTINGS, settings || {});
    var seen = {};
    var out = [];
    (links || []).forEach(function (l) {
      if (!l || !isCapturableUrl(l.url)) return;
      if (seen[l.url]) return;
      seen[l.url] = true;
      if (domainExcluded(hostnameOf(l.url), s.excludedDomains)) return;
      var ext = extOf(l.url);
      var isMedia = l.kind === 'video' || l.kind === 'audio';
      if (!isMedia && GRAB_EXTS.indexOf(ext) === -1) return;
      out.push({ url: l.url, text: (l.text || '').slice(0, 120), kind: l.kind || 'link', ext: ext });
    });
    return out.slice(0, 200);
  }

  var api = {
    DEFAULT_SETTINGS: DEFAULT_SETTINGS,
    GRAB_EXTS: GRAB_EXTS,
    hostnameOf: hostnameOf,
    isCapturableUrl: isCapturableUrl,
    extOf: extOf,
    filenameFromUrl: filenameFromUrl,
    pickFilename: pickFilename,
    parseList: parseList,
    domainExcluded: domainExcluded,
    shouldCapture: shouldCapture,
    filterLinks: filterLinks,
    isHlsUrl: isHlsUrl,
    isDashUrl: isDashUrl,
    streamKind: streamKind,
    pickStreamForVideo: pickStreamForVideo,
    titleFilename: titleFilename
  };
  root.YDMLogic = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof self !== 'undefined' ? self : globalThis);
