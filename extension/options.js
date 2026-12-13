'use strict';
var $ = function (id) { return document.getElementById(id); };
function msg(m) { return chrome.runtime.sendMessage(m); }

document.addEventListener('DOMContentLoaded', function () {
  msg({ type: 'getSettings' }).then(function (s) {
    $('enabled').checked = !!s.enabled;
    $('mode').value = s.mode;
    $('server').value = s.server;
    $('conn').value = String(s.connections);
    $('minSize').value = s.minSizeMB;
    $('exts').value = s.captureExts;
    $('excluded').value = s.excludedDomains;
    $('cookies').checked = !!s.sendCookies;
    $('overlay').checked = s.overlay !== false;
    $('clipnotify').checked = s.clipboardNotify !== false;
  });
  $('save').addEventListener('click', function () {
    msg({ type: 'setSettings', patch: {
      enabled: $('enabled').checked,
      mode: $('mode').value,
      server: $('server').value.trim() || 'http://127.0.0.1:8765',
      connections: Number($('conn').value),
      minSizeMB: Number($('minSize').value) || 0,
      captureExts: $('exts').value,
      excludedDomains: $('excluded').value,
      sendCookies: $('cookies').checked,
      overlay: $('overlay').checked,
      clipboardNotify: $('clipnotify').checked
    }}).then(function () {
      $('saved').textContent = 'Saved ✓';
      setTimeout(function () { $('saved').textContent = ''; }, 2000);
    });
  });
});
