// SMALL BEHAVIOURS FOR THE NEWER PAGES (no inline scripts are allowed, so they live here).
// 1) Buttons marked data-print open the browser's print dialog (weekly and monthly reports have a print stylesheet).
// 2) The live page: every 5 seconds ask the server for the newest value of each quantity and update the tiles in place;
//    every 30 seconds fetch freshly drawn charts. Polling pauses while the tab is hidden. Without JavaScript the page still shows stored values.
(function () {
  document.querySelectorAll('[data-print]').forEach(function (b) { b.addEventListener('click', function () { window.print(); }); });

  var root = document.getElementById('live-root');
  var bl = document.querySelector('[data-live-building]');
  if (!root && !bl) return;
  var source = root ? root.getAttribute('data-source') : '';
  function ageText(s) { return s < 90 ? s + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago'; }
  function snapshot() {
    if (document.hidden) return;
    fetch((root ? root.getAttribute('data-snapshot') : '/api/live/snapshot') + '?source=' + encodeURIComponent(source), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (!j) return;
        if (root) root.querySelectorAll('[data-param]').forEach(function (t) {
          var v = j.values[t.getAttribute('data-param')], n = t.querySelector('.v'), a = t.querySelector('.age');
          if (v) { n.textContent = v.value.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 3 }); a.textContent = ageText(v.age_s) + (v.live ? ' · live' : ''); }
          else { n.textContent = '–'; a.textContent = 'no reading'; }
        });
        if (bl && j.building) {
          bl.firstChild.textContent = Math.round(j.building.kw).toLocaleString();
          var note = document.getElementById('bl-note');
          if (note) note.textContent = j.building.reporting + ' of ' + j.building.meters + ' meters reporting.';
        }
      }).catch(function () {});
  }
  function charts() {
    if (document.hidden || !root) return;
    fetch(root.getAttribute('data-charts') + '?source=' + encodeURIComponent(source), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (h) { if (h) document.getElementById('charts').innerHTML = h; }).catch(function () {});
  }
  snapshot();
  setInterval(snapshot, 5000);
  setInterval(charts, 30000);
})();
