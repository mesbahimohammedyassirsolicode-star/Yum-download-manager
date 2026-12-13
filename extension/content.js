// YDM content script — download button over videos, with an HLS quality menu.
'use strict';
(function () {
  var L = window.YDMLogic;
  if (!L) return;

  var style = document.createElement('style');
  style.textContent =
    '.ydm-btn{position:fixed;z-index:2147483647;background:rgba(13,17,23,.92);color:#f0883e;' +
    'border:1px solid #f0883e;border-radius:999px;padding:5px 12px;font:700 13px system-ui,sans-serif;' +
    'cursor:pointer;display:none;box-shadow:0 2px 10px rgba(0,0,0,.45)}' +
    '.ydm-btn:hover{background:#f0883e;color:#14100c}' +
    '.ydm-menu{position:fixed;z-index:2147483647;background:#161b22;color:#e6edf3;border:1px solid #30363d;' +
    'border-radius:10px;padding:6px;display:none;min-width:210px;font:13px system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.5)}' +
    '.ydm-menu button{display:block;width:100%;text-align:left;background:transparent;color:#e6edf3;border:0;' +
    'padding:8px 10px;border-radius:7px;cursor:pointer;font:13px system-ui,sans-serif}' +
    '.ydm-menu button:hover{background:#21262d}' +
    '.ydm-menu .ydm-head{color:#8b949e;font-size:12px;padding:5px 10px}' +
    '.ydm-toast{position:fixed;z-index:2147483647;bottom:18px;left:50%;transform:translateX(-50%);' +
    'background:#161b22;color:#e6edf3;border:1px solid #f0883e;border-radius:999px;padding:8px 16px;' +
    'font:13px system-ui,sans-serif;display:none}';
  document.documentElement.appendChild(style);

  var toast = document.createElement('div');
  toast.className = 'ydm-toast';
  document.documentElement.appendChild(toast);
  var toastTimer = null;
  function showToast(text) {
    toast.textContent = text;
    toast.style.display = 'block';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.style.display = 'none'; }, 3200);
  }

  function msg(m) { return chrome.runtime.sendMessage(m); }

  var tracked = new WeakMap();   // video -> {btn, menu, hideTimer}

  function position(btn, menu, video) {
    var r = video.getBoundingClientRect();
    btn.style.top = (r.top + 8) + 'px';
    btn.style.left = (r.left + 8) + 'px';
    if (menu) {
      menu.style.top = (r.top + 42) + 'px';
      menu.style.left = (r.left + 8) + 'px';
    }
  }

  function visible(video) {
    var r = video.getBoundingClientRect();
    return r.width >= 200 && r.height >= 110 && r.bottom > 0 && r.top < innerHeight;
  }

  function closeMenus(except) {
    document.querySelectorAll('.ydm-menu').forEach(function (m) {
      if (m !== except) m.style.display = 'none';
    });
  }

  function sendDownload(stream, quality) {
    var ext = stream.kind === 'file' ? (L.extOf(stream.url) || 'mp4') : 'mp4';
    msg({
      type: 'send', url: stream.url, quality: quality || 'best',
      filename: L.titleFilename(document.title, ext), referer: location.href
    }).then(function (r) {
      showToast(r && r.ok ? 'Sent to YDM ✓' : 'YDM is not running — start: python ydm.py serve');
    }).catch(function () { showToast('YDM is not running — start: python ydm.py serve'); });
  }

  function openMenu(video, menu) {
    closeMenus(menu);
    menu.style.display = 'block';
    menu.innerHTML = '<div class="ydm-head">Looking for the stream...</div>';
    msg({ type: 'getStreams' }).then(function (r) {
      var stream = L.pickStreamForVideo(video.currentSrc || video.src || '', (r && r.streams) || []);
      if (!stream) {
        menu.innerHTML = '<div class="ydm-head">No downloadable stream found for this video.</div>';
        return;
      }
      if (stream.kind === 'dash') {
        menu.innerHTML = '<div class="ydm-head">DASH stream — not supported in YDM yet.</div>';
        return;
      }
      if (stream.kind === 'file') {
        menu.innerHTML = '';
        var b = document.createElement('button');
        b.textContent = '⬇ Download video with YDM';
        b.addEventListener('click', function () { menu.style.display = 'none'; sendDownload(stream, 'best'); });
        menu.appendChild(b);
        return;
      }
      // HLS: quality menu
      menu.innerHTML = '<div class="ydm-head">Loading qualities...</div>';
      msg({ type: 'hlsInfo', url: stream.url, referer: location.href }).then(function (info) {
        var variants = (info && info.info && info.info.variants) || [];
        menu.innerHTML = '';
        var head = document.createElement('div');
        head.className = 'ydm-head';
        head.textContent = 'Choose quality' + (info && info.info && info.info.is_live ? ' (live: current snapshot)' : '');
        menu.appendChild(head);
        var best = document.createElement('button');
        best.textContent = '⬇ Best quality';
        best.addEventListener('click', function () { menu.style.display = 'none'; sendDownload(stream, 'best'); });
        menu.appendChild(best);
        variants.forEach(function (v) {
          if (!v.height && !v.bandwidth) return;
          var btn = document.createElement('button');
          var mbps = v.bandwidth ? ' · ' + (v.bandwidth / 1e6).toFixed(1) + ' Mbps' : '';
          btn.textContent = '⬇ ' + (v.height ? v.height + 'p' : 'Quality') + mbps;
          btn.addEventListener('click', function () {
            menu.style.display = 'none';
            sendDownload(stream, v.height ? String(v.height) : 'best');
          });
          menu.appendChild(btn);
        });
      }).catch(function () {
        menu.innerHTML = '';
        var b2 = document.createElement('button');
        b2.textContent = '⬇ Download best quality';
        b2.addEventListener('click', function () { menu.style.display = 'none'; sendDownload(stream, 'best'); });
        menu.appendChild(b2);
      });
    }).catch(function () {
      menu.innerHTML = '<div class="ydm-head">Something went wrong — try again.</div>';
    });
  }

  function attach(video) {
    if (tracked.has(video)) return;
    var btn = document.createElement('button');
    btn.className = 'ydm-btn';
    btn.textContent = '⬇ YDM';
    var menu = document.createElement('div');
    menu.className = 'ydm-menu';
    document.documentElement.appendChild(btn);
    document.documentElement.appendChild(menu);
    var state = { btn: btn, menu: menu, hideTimer: null };
    tracked.set(video, state);

    function show() {
      if (!visible(video)) { btn.style.display = 'none'; return; }
      position(btn, menu, video);
      btn.style.display = 'block';
      clearTimeout(state.hideTimer);
    }
    function hideSoon() {
      clearTimeout(state.hideTimer);
      state.hideTimer = setTimeout(function () {
        if (menu.style.display !== 'block') btn.style.display = 'none';
      }, 900);
    }
    video.addEventListener('mouseenter', show);
    video.addEventListener('mouseleave', hideSoon);
    video.addEventListener('pause', show);
    video.addEventListener('play', hideSoon);
    btn.addEventListener('mouseenter', show);
    btn.addEventListener('mouseleave', hideSoon);
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      if (menu.style.display === 'block') { menu.style.display = 'none'; return; }
      position(btn, menu, video);
      openMenu(video, menu);
    });
    menu.addEventListener('mouseenter', show);
    menu.addEventListener('mouseleave', hideSoon);
    // paused videos get the button without hover (discoverability)
    if (video.paused) show();
  }

  function scan() {
    document.querySelectorAll('video').forEach(attach);
  }

  document.addEventListener('click', function () { closeMenus(null); });
  window.addEventListener('scroll', function () {
    document.querySelectorAll('video').forEach(function (v) {
      var st = tracked.get(v);
      if (st && st.btn.style.display === 'block') position(st.btn, st.menu, v);
    });
  }, true);
  window.addEventListener('resize', scan);

  msg({ type: 'getSettings' }).then(function (s) {
    if (s && s.overlay === false) return;
    scan();
    setInterval(scan, 2000);
    var mo = new MutationObserver(function () { scan(); });
    mo.observe(document.documentElement, { childList: true, subtree: true });
  }).catch(function () {});
})();
