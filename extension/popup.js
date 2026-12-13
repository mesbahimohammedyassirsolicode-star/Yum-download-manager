'use strict';
var $ = function (id) { return document.getElementById(id); };
var settings = null;
var grabLinks = [];
var grabReferer = '';

function msg(m) { return chrome.runtime.sendMessage(m); }
function human(n) { var u = ['B','KB','MB','GB','TB'], i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return n.toFixed(1) + ' ' + u[i]; }
var stEn = { downloading: 'Downloading', paused: 'Paused', queued: 'Queued', done: 'Done', error: 'Error', cancelled: 'Cancelled' };

function renderList(items) {
  $('list').innerHTML = (items || []).slice(0, 6).map(function (it) {
    var pct = Math.round((it.progress || 0) * 100);
    var btn = '';
    if (it.status === 'downloading') btn = '<button class="ghost" data-act="pause" data-id="' + it.id + '">Pause</button>';
    if (['paused','error','cancelled'].indexOf(it.status) >= 0) btn = '<button class="ghost" data-act="resume" data-id="' + it.id + '">Resume</button>';
    return '<div class="item"><div class="name">' + it.filename + '</div>'
      + '<div class="meta">' + (stEn[it.status] || it.status)
      + (it.size ? ' · ' + human(it.downloaded) + ' / ' + human(it.size) : '')
      + (it.speed_bps ? ' · ' + human(it.speed_bps) + '/s' : '') + '</div>'
      + '<div class="bar"><i style="width:' + pct + '%"></i></div>'
      + '<div class="row"><span class="mut">' + pct + '%</span>' + btn + '</div></div>';
  }).join('') || '<p class="mut">No downloads yet.</p>';
  document.querySelectorAll('[data-act]').forEach(function (b) {
    b.addEventListener('click', function () {
      msg({ type: 'action', action: b.dataset.act, id: b.dataset.id }).then(refresh);
    });
  });
}

function refresh() {
  msg({ type: 'ping' }).then(function (r) {
    var ok = r && r.ok;
    $('dot').className = 'dot' + (ok ? ' ok' : '');
    $('serverMsg').textContent = ok ? '' : 'YDM server is not running — start it: python ydm.py serve';
    if (ok) return msg({ type: 'list' }).then(function (d) { renderList(d.items); });
  }).catch(function () {
    $('dot').className = 'dot';
    $('serverMsg').textContent = 'YDM server is not running — start it: python ydm.py serve';
  });
}

function renderGrab() {
  $('grabList').innerHTML = grabLinks.map(function (l, i) {
    return '<div class="linkrow"><input type="checkbox" class="gl" data-i="' + i + '" checked>'
      + '<span>' + l.url + '</span></div>';
  }).join('') || '<p class="mut">No downloadable links found.</p>';
}

let lastSuggSig = '';
function renderSuggestions(list) {
  var sig = (list || []).map(function (s) { return s.id; }).join(',');
  if (sig === lastSuggSig) return;
  lastSuggSig = sig;
  var box = $('suggBox');
  if (!list || !list.length) { box.classList.add('hidden'); return; }
  box.classList.remove('hidden');
  $('suggList').innerHTML = list.map(function (sg) {
    return '<div class="item"><div class="name">' + sg.filename + (sg.kind === 'hls' ? ' (HLS)' : '') + '</div>'
      + '<div class="meta" style="word-break:break-all">' + sg.url + '</div>'
      + '<div class="row"><button data-sugg="' + sg.id + '" data-act="accept">Download</button>'
      + '<button data-sugg="' + sg.id + '" data-act="dismiss">Dismiss</button></div></div>';
  }).join('');
  $('suggList').querySelectorAll('[data-sugg]').forEach(function (b) {
    b.addEventListener('click', function () {
      msg({ type: 'suggestionAction', id: b.dataset.sugg, action: b.dataset.act }).then(function () { refresh(); loadSuggestions(); });
    });
  });
}

function loadSuggestions() {
  msg({ type: 'suggestions' }).then(function (r) { renderSuggestions((r && r.suggestions) || []); }).catch(function () {});
}

function renderStreams(streams, referer) {
  var box = $('streams');
  if (!streams || !streams.length) {
    box.innerHTML = '<p class="mut">No stream detected on this page yet — play the video a little.</p>';
    return;
  }
  box.innerHTML = streams.map(function (s, i) {
    var name = s.url.split('/').pop().split('?')[0];
    return '<div class="item"><div class="name">' + name + '</div>'
      + '<div class="meta">' + (s.kind === 'hls' ? 'HLS' : s.kind === 'dash' ? 'DASH (unsupported)' : 'File') + '</div>'
      + '<div class="row"><select id="q' + i + '"><option value="best">Best quality</option></select>'
      + (s.kind === 'dash' ? '' : '<button data-stream="' + i + '">Download</button>') + '</div></div>';
  }).join('');
  streams.forEach(function (s, i) {
    if (s.kind !== 'hls') return;
    msg({ type: 'hlsInfo', url: s.url, referer: referer }).then(function (r) {
      var sel = $('q' + i);
      if (!sel || !r || !r.info) return;
      (r.info.variants || []).forEach(function (v) {
        if (!v.height) return;
        var o = document.createElement('option');
        o.value = String(v.height);
        o.textContent = v.height + 'p' + (v.bandwidth ? ' · ' + (v.bandwidth / 1e6).toFixed(1) + ' Mbps' : '');
        sel.appendChild(o);
      });
    }).catch(function () {});
  });
  box.querySelectorAll('[data-stream]').forEach(function (b) {
    b.addEventListener('click', function () {
      var s = streams[Number(b.dataset.stream)];
      var q = $('q' + b.dataset.stream);
      msg({ type: 'send', url: s.url, quality: q ? q.value : 'best', referer: referer }).then(refresh);
    });
  });
}

function loadStreams() {
  msg({ type: 'getStreams' }).then(function (r) {
    renderStreams((r && r.streams) || [], (r && r.referer) || '');
  }).catch(function () { renderStreams([], ''); });
}

document.addEventListener('DOMContentLoaded', function () {
  msg({ type: 'getSettings' }).then(function (s) {
    settings = s;
    $('enabled').checked = !!s.enabled;
    $('mode').value = s.mode;
    $('conn').value = String(s.connections);
  });
  $('enabled').addEventListener('change', function () { msg({ type: 'setSettings', patch: { enabled: $('enabled').checked } }); });
  $('mode').addEventListener('change', function () { msg({ type: 'setSettings', patch: { mode: $('mode').value } }); });
  $('conn').addEventListener('change', function () { msg({ type: 'setSettings', patch: { connections: Number($('conn').value) } }); });
  $('open').addEventListener('click', function () {
    var base = (settings && settings.server) || 'http://127.0.0.1:8765';
    chrome.tabs.create({ url: base });
  });
  $('opts').addEventListener('click', function () { chrome.runtime.openOptionsPage(); });
  $('grabBtn').addEventListener('click', function () {
    $('grabBox').classList.remove('hidden');
    $('grabList').innerHTML = '<p class="mut">Reading the page...</p>';
    msg({ type: 'grab' }).then(function (r) {
      grabLinks = (r && r.links) || [];
      grabReferer = (r && r.referer) || '';
      renderGrab();
    }).catch(function () { $('grabList').innerHTML = '<p class="mut">Could not read this page.</p>'; });
  });
  $('sendSel').addEventListener('click', function () {
    var chosen = [];
    document.querySelectorAll('.gl:checked').forEach(function (c) { chosen.push(grabLinks[Number(c.dataset.i)]); });
    if (!chosen.length) return;
    msg({ type: 'sendMany', links: chosen, referer: grabReferer }).then(function () { refresh(); });
  });
  refresh();
  loadStreams();
  loadSuggestions();
  setInterval(function () { refresh(); loadSuggestions(); }, 2000);
});
