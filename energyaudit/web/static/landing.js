// Front page animation. Everything on this page is made-up illustration: no data is read from the server.
// What it does: draws the data pipeline as SVG, sends particles along curved paths between the stages, and narrates each
// event in plain English while highlighting the stage it belongs to. Two small cards (load rods, live gauges) and a
// set of counters move with it. Controls: Back, Pause/Play, Step. With prefers-reduced-motion there is no autoplay and no
// particles: the same story is a step-through. Without JavaScript the HTML already holds the stages as a numbered list.
(function () {
  'use strict';
  var svg = document.getElementById('pipe');
  if (!svg) return;
  document.documentElement.classList.add('js');
  var NS = 'http://www.w3.org/2000/svg';
  var reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  function $(id) { return document.getElementById(id); }
  function mk(name, attrs, parent) {
    var e = document.createElementNS(NS, name);
    for (var k in attrs) if (Object.prototype.hasOwnProperty.call(attrs, k)) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function easeIO(u) { return -(Math.cos(Math.PI * u) - 1) / 2; }
  function fmt(n) { return Math.round(n).toLocaleString('en-US'); }

  // ---------------------------------------------------------------- the pipeline: stages and arrows
  var NW = 124, NH = 58;
  var NODES = {
    files:     { x: 70,  y: 110, t: 'Meter files',      s: '30-minute CSV' },
    live:      { x: 70,  y: 300, t: 'Live feed',        s: 'V · A · PF · kW' },
    insp:      { x: 235, y: 205, t: 'Inspector',        s: 'units, gaps, repeats' },
    bin:       { x: 235, y: 392, t: 'Rejected',         s: 'kept with a reason', w: 112, h: 46, cls: 'bin' },
    store:     { x: 395, y: 205, t: 'SQLite store',     s: 'one row per reading' },
    maths:     { x: 555, y: 85,  t: 'Energy maths',     s: 'kWh · peak kW' },
    faults:    { x: 555, y: 205, t: 'Meter checks',     s: 'stuck · silent · off' },
    anom:      { x: 555, y: 325, t: 'Anomaly rules',    s: 'rules vs typical' },
    analytics: { x: 715, y: 140, t: 'Equipment advice', s: 'top users, tips' },
    writer:    { x: 715, y: 290, t: 'AI summary',       s: 'JSON, fixed fields' },
    verifier:  { x: 880, y: 290, t: 'Number check',     s: 'figures vs database' },
    report:    { x: 880, y: 140, t: 'Reports',          s: 'day · week · month' }
  };
  // id, from, to, side leaving the first stage, side entering the second
  var EDGE_DEFS = [
    ['e1', 'files', 'insp', 'r', 'l'], ['e2', 'live', 'insp', 'r', 'l'], ['e3', 'insp', 'store', 'r', 'l'], ['e4', 'insp', 'bin', 'b', 't'],
    ['e5', 'store', 'maths', 'r', 'l'], ['e6', 'store', 'faults', 'r', 'l'], ['e7', 'store', 'anom', 'r', 'l'],
    ['e8', 'maths', 'analytics', 'r', 'l'], ['e9', 'faults', 'analytics', 'r', 'l'], ['e10', 'anom', 'writer', 'r', 'l'],
    ['e11', 'analytics', 'writer', 'b', 't'], ['e12', 'writer', 'verifier', 'r', 'l'], ['e13', 'verifier', 'report', 't', 'b'],
    ['e14', 'verifier', 'writer', 'b', 'b'], ['e15', 'analytics', 'report', 'r', 'l']
  ];
  var ZONES = [[70, 'Arrive'], [315, 'Check and keep'], [555, 'Measure'], [798, 'Explain and check']];

  function anchor(n, side) {
    var w = n.w || NW, h = n.h || NH;
    return side === 'r' ? [n.x + w / 2, n.y] : side === 'l' ? [n.x - w / 2, n.y] : side === 't' ? [n.x, n.y - h / 2] : [n.x, n.y + h / 2];
  }
  function pathFor(a, b, s1, s2) {
    var d;
    if (s1 === 'b' && s2 === 'b') d = 'M' + a[0] + ',' + a[1] + ' C' + a[0] + ',' + (a[1] + 92) + ' ' + b[0] + ',' + (b[1] + 92) + ' ' + b[0] + ',' + b[1];
    else if (s1 === 'r' || s1 === 'l') { var dx = Math.max(24, Math.abs(b[0] - a[0]) / 2); d = 'M' + a[0] + ',' + a[1] + ' C' + (a[0] + dx) + ',' + a[1] + ' ' + (b[0] - dx) + ',' + b[1] + ' ' + b[0] + ',' + b[1]; }
    else { var dy = (b[1] - a[1]) / 2; d = 'M' + a[0] + ',' + a[1] + ' C' + a[0] + ',' + (a[1] + dy) + ' ' + b[0] + ',' + (b[1] - dy) + ' ' + b[0] + ',' + b[1]; }
    return d;
  }

  var defs = mk('defs', {}, svg);
  var mkr = mk('marker', { id: 'ah', viewBox: '0 0 10 10', refX: '8', refY: '5', markerWidth: '6', markerHeight: '6', orient: 'auto-start-reverse' }, defs);
  mk('path', { d: 'M0,1 L9,5 L0,9 z', 'class': 'arrow' }, mkr);
  ZONES.forEach(function (z) { var t = mk('text', { x: z[0], y: 18, 'class': 'zonelabel', 'text-anchor': 'middle' }, svg); t.textContent = z[1]; });
  var gEdges = mk('g', {}, svg), gNodes = mk('g', {}, svg), gPart = mk('g', { 'class': 'particles' }, svg);
  var edges = {}, nodes = {};
  EDGE_DEFS.forEach(function (d) {
    var a = anchor(NODES[d[1]], d[3]), b = anchor(NODES[d[2]], d[4]);
    var p = mk('path', { d: pathFor(a, b, d[3], d[4]), 'class': 'pipe-edge' + (d[0] === 'e14' ? ' retry' : ''), 'marker-end': 'url(#ah)' }, gEdges);
    edges[d[0]] = { id: d[0], to: d[2], path: p, len: p.getTotalLength() };
  });
  Object.keys(NODES).forEach(function (id) {
    var n = NODES[id], w = n.w || NW, h = n.h || NH;
    var g = mk('g', { 'class': 'node' + (n.cls ? ' ' + n.cls : ''), 'data-id': id }, gNodes);
    mk('rect', { x: n.x - w / 2, y: n.y - h / 2, width: w, height: h, rx: 14 }, g);
    mk('text', { x: n.x, y: n.y - 3, 'class': 't' }, g).textContent = n.t;
    mk('text', { x: n.x, y: n.y + 14, 'class': 's' }, g).textContent = n.s;
    nodes[id] = { g: g, def: n, timer: 0 };
  });

  // ---------------------------------------------------------------- the story: one event per step
  // s = stage that is active, hl = arrows shown as "carrying data", r = routes the particles take (arrow ids), kind = particle look,
  // d = counter changes. All figures are invented.
  var EVENTS = [
    { s: 'files', hl: ['e1'], r: [['e1']], text: 'A meter file arrives and is opened.' },
    { s: 'live', hl: ['e2'], r: [['e2']], kind: 'live', text: 'A live reading arrives: 12.4 kW at 230 V.' },
    { s: 'insp', hl: ['e3'], r: [['e3']], text: 'Checking units, gaps and duplicates.' },
    { s: 'insp', hl: ['e4'], r: [['e1', 'e4']], kind: 'bad', n: 2, flash: true, text: 'A duplicate reading is rejected.' },
    { s: 'insp', hl: ['e4'], r: [['e2', 'e4']], kind: 'bad', n: 2, flash: true, text: 'An impossible value is rejected and listed.' },
    { s: 'store', hl: ['e5', 'e6', 'e7'], r: [['e5'], ['e6'], ['e7']], n: 6, text: 'Good readings are saved to SQLite.' },
    { s: 'maths', hl: ['e8'], r: [['e8']], text: 'Readings become kWh: 2,104 kWh, peak 412 kW.' },
    { s: 'faults', hl: ['e9'], r: [['e9']], d: { fault: 1 }, text: 'A meter stuck at 6.25 kW is flagged.' },
    { s: 'anom', hl: ['e10'], r: [['e10']], d: { anom: 2 }, text: 'High night use raises an anomaly.' },
    { s: 'analytics', hl: ['e11', 'e15'], r: [['e11'], ['e15']], text: 'Equipment left on overnight is found: about 800 kWh a month to save.' },
    { s: 'writer', hl: ['e12'], r: [['e12']], text: 'The AI drafts a summary from the computed figures.' },
    { s: 'verifier', hl: ['e14'], r: [['e14']], kind: 'retry', d: { chk: 12, ok: 11 }, text: 'A wrong number is caught and sent back.' },
    { s: 'writer', hl: ['e12'], r: [['e12']], text: 'The second draft uses the right number.' },
    { s: 'verifier', hl: ['e13'], r: [['e13']], d: { chk: 12, ok: 12 }, text: 'All 12 figures match. Summary published.' },
    { s: 'report', hl: [], r: [], text: 'The daily report is ready.' }
  ];
  var N = EVENTS.length, EVENT_MS = 5600;
  var ROW_OF = { files: 'insp', live: 'insp', insp: 'insp', bin: 'insp', store: 'store', maths: 'checks', faults: 'checks', anom: 'checks', analytics: 'advice', writer: 'writer', verifier: 'verify', report: 'verify' };

  // captions come from the HTML list, so the words live in one place
  var cap = {};
  Array.prototype.forEach.call(document.querySelectorAll('#stages li'), function (li) {
    var st = li.querySelector('strong');
    cap[li.getAttribute('data-stage')] = { t: st ? st.textContent.replace(/\.$/, '') : '', d: li.textContent.replace(st ? st.textContent : '', '').trim() };
  });
  var stageList = $('stage-list'); if (stageList) stageList.removeAttribute('open');

  // ---------------------------------------------------------------- elements
  var elNow = $('now'), elTag = $('now-tag'), elSr = $('sr-live');
  var pills = [$('pill'), $('pill2')], rows = {};
  Array.prototype.forEach.call(document.querySelectorAll('#rows div'), function (r) { rows[r.getAttribute('data-row')] = r; });
  var bPlay = $('c-play'), icPause = $('ic-pause'), icPlay = $('ic-play'), scroller = $('scroller');

  // ---------------------------------------------------------------- counters
  var target = { proc: 0, rej: 0, anom: 0, fault: 0, chk: 0, ok: 0 }, shown = { proc: 0, rej: 0, anom: 0, fault: 0, chk: 0, ok: 0 };
  var out = { proc: $('n-proc'), rej: $('n-rej'), anom: $('n-anom'), fault: $('n-fault'), chk: $('n-chk') }, outMatch = $('n-match'), outChk2 = $('n-chk2');
  var ticksSvg = $('ticks'), ticks = [];
  for (var ti = 0; ti < 60; ti++) ticks.push(mk('line', { x1: 3 + ti * 4.9, x2: 3 + ti * 4.9, y1: 3, y2: 23 }, ticksSvg));
  function paintCounters(instant) {
    Object.keys(target).forEach(function (k) {
      shown[k] = instant ? target[k] : shown[k] + (target[k] - shown[k]) * 0.14;
      if (Math.abs(target[k] - shown[k]) < 0.5) shown[k] = target[k];
    });
    out.proc.textContent = fmt(shown.proc); out.rej.textContent = fmt(shown.rej); out.anom.textContent = fmt(shown.anom);
    out.fault.textContent = fmt(shown.fault); out.chk.textContent = fmt(shown.chk); outChk2.textContent = fmt(shown.chk); outMatch.textContent = fmt(shown.ok);
    var on = shown.chk > 0 ? Math.round(60 * shown.ok / shown.chk) : 0;
    ticks.forEach(function (t, i) { t.setAttribute('class', i < on ? 'on' : ''); });
  }

  // ---------------------------------------------------------------- particles
  var parts = [], pool = [];
  function circle(kind) {
    var c = pool.pop() || mk('circle', { r: 4 }, gPart);
    c.setAttribute('class', 'p' + (kind ? ' ' + kind : '')); c.setAttribute('r', kind === 'bad' ? 4.8 : 4); c.setAttribute('visibility', 'visible');
    return c;
  }
  function spawn(route, kind, delay) {
    if (reduce) return;
    parts.push({ route: route, i: 0, t: 0, kind: kind || '', delay: delay || 0, v: 0.85 + Math.random() * 0.5, c: null });
  }
  function arrive(nodeId, p) {
    var nd = nodes[nodeId]; if (!nd) return;
    nd.g.classList.remove('pulse'); void nd.g.getBoundingClientRect(); nd.g.classList.add('pulse');
    if (nodeId === 'store') target.proc += 48;
    if (nodeId === 'bin') { target.rej += 1; nd.g.classList.add('bad'); clearTimeout(nd.timer); nd.timer = setTimeout(function () { nd.g.classList.remove('bad'); }, 700); }
    if (nodeId === 'insp' && p.kind === 'bad') { nodes.insp.g.classList.add('bad'); clearTimeout(nodes.insp.timer); nodes.insp.timer = setTimeout(function () { nodes.insp.g.classList.remove('bad'); }, 600); }
  }
  function stepParticles(dt) {
    for (var k = parts.length - 1; k >= 0; k--) {
      var p = parts[k];
      if (p.delay > 0) { p.delay -= dt; continue; }
      var e = edges[p.route[p.i]];
      if (!p.c) p.c = circle(p.kind);
      p.t += dt * 150 * p.v / e.len;
      if (p.t >= 1) {
        arrive(e.to, p);
        p.i++; p.t = 0;
        if (p.i >= p.route.length) { p.c.setAttribute('visibility', 'hidden'); pool.push(p.c); parts.splice(k, 1); continue; }
        e = edges[p.route[p.i]];
      }
      var pt = e.path.getPointAtLength(easeIO(p.t) * e.len);
      p.c.setAttribute('cx', pt.x.toFixed(1)); p.c.setAttribute('cy', pt.y.toFixed(1));
    }
  }
  var BACKGROUND = [['e1', 'e3', 'e5', 'e8', 'e15'], ['e2', 'e3', 'e6', 'e9', 'e11', 'e12', 'e13'], ['e1', 'e3', 'e7', 'e10', 'e12', 'e13'], ['e2', 'e3', 'e5', 'e8', 'e11', 'e12', 'e13'], ['e1', 'e4']];
  var bgTimer = 0;
  function spawnBackground(dt) {
    bgTimer -= dt;
    if (bgTimer > 0 || parts.length > 38) return;
    bgTimer = 0.45 + Math.random() * 0.5;
    var r = BACKGROUND[Math.floor(Math.random() * (Math.random() < 0.12 ? BACKGROUND.length : BACKGROUND.length - 1))];
    spawn(r, r[0] === 'e2' ? 'live' : (r[r.length - 1] === 'e4' ? 'bad' : ''));
  }

  // ---------------------------------------------------------------- the load rods (orange card)
  var rodsSvg = $('rods'), RODS = 48, rods = [], peakDot;
  function shape(i) {
    var h = i / 2, a = clamp((h - 6) / 3, 0, 1), d = clamp((20 - h) / 3, 0, 1);
    return 0.16 + 0.84 * Math.min(a, d) * (1 - 0.12 * Math.exp(-Math.pow((h - 13) / 0.9, 2)));
  }
  var peakI = 0; for (var ri = 0; ri < RODS; ri++) { if (shape(ri) > shape(peakI)) peakI = ri; }
  for (ri = 0; ri < RODS; ri++) rods.push(mk('line', { x1: 8 + ri * 9.6, x2: 8 + ri * 9.6, y1: 75, y2: 75, 'class': 'rod' }, rodsSvg));
  peakDot = mk('circle', { r: 3.4, 'class': 'peak', cx: 8 + peakI * 9.6, cy: 75 }, rodsSvg);
  var kwOut = $('kw-now');
  function paintRods(time, still) {
    var reveal = still ? 2 : clamp(time / 2.8, 0, 1) * 1.35, cur = still ? peakI : Math.floor(time / 1.1) % RODS, kwShown = 0;
    for (var i = 0; i < RODS; i++) {
      var grow = still ? 1 : easeIO(clamp(reveal * RODS * 0.7 - i * 0.7 + 1, 0, 6) / 6);
      var wob = still ? 0 : Math.sin(time * 1.4 + i * 0.8) * 0.045;
      var half = 4 + 64 * (shape(i) + wob) * grow;
      rods[i].setAttribute('y1', (75 - half).toFixed(1)); rods[i].setAttribute('y2', (75 + half).toFixed(1));
      var now = i === cur; var was = rods[i].getAttribute('class').indexOf('now') > -1;
      if (now !== was) rods[i].setAttribute('class', 'rod' + (now ? ' now' : ''));
      if (now) kwShown = 60 + 352 * (shape(i) + wob);
    }
    var ph = 4 + 64 * shape(peakI) * (still ? 1 : easeIO(clamp(reveal * RODS * 0.7 - peakI * 0.7 + 1, 0, 6) / 6));
    peakDot.setAttribute('cy', (75 - ph - 9).toFixed(1));
    kwOut.textContent = fmt(kwShown);
  }

  // ---------------------------------------------------------------- the live gauges (fill boxes)
  var boxSvg = $('boxes');
  var GAUGES = [
    { lab: 'Voltage V', cls: 'teal', base: 231, amp: 2.4, lo: 207, hi: 253, dec: 0 },
    { lab: 'Current A', cls: 'teal', base: 17.8, amp: 3.5, lo: 0, hi: 40, dec: 1 },
    { lab: 'Power factor', cls: 'amber', base: 0.93, amp: 0.025, lo: 0, hi: 1, dec: 2 },
    { lab: 'Power kW', cls: 'teal', base: 12.4, amp: 2.4, lo: 0, hi: 25, dec: 1 }
  ];
  GAUGES.forEach(function (g, i) {
    var x = 6 + i * 78;
    mk('rect', { x: x, y: 4, width: 64, height: 100, rx: 14, 'class': 'well' }, boxSvg);
    g.lvl = mk('rect', { x: x, y: 104, width: 64, height: 0, rx: 14, 'class': 'lvl ' + g.cls }, boxSvg);
    g.val = mk('text', { x: x + 32, y: 134, 'class': 'val' }, boxSvg);
    mk('text', { x: x + 32, y: 155, 'class': 'lab' }, boxSvg).textContent = g.lab;
    g.x = x;
  });
  function paintGauges(time, still) {
    GAUGES.forEach(function (g, i) {
      var v = g.base + (still ? 0 : g.amp * (Math.sin(time * (0.9 + i * 0.37) + i) * 0.7 + Math.sin(time * 2.3 + i * 2) * 0.3));
      var lvl = clamp((v - g.lo) / (g.hi - g.lo), 0.04, 1), h = 100 * lvl;
      g.lvl.setAttribute('y', (104 - h).toFixed(1)); g.lvl.setAttribute('height', h.toFixed(1));
      g.val.textContent = v.toFixed(g.dec);
    });
  }

  // ---------------------------------------------------------------- showing one event
  var idx = 0, steps = -1, playing = true, evT = 0, lastSr = 0, srPending = null;
  function clock(n) {
    var s = 9 * 3600 + 2 * 60 + 10 + n * 7, h = Math.floor(s / 3600) % 24, m = Math.floor(s / 60) % 60, sec = s % 60;
    return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m + ':' + (sec < 10 ? '0' : '') + sec;
  }
  function tagOf(stage) { return (NODES[stage] || {}).t || ''; }
  function plain(html) { return html.replace(/<[^>]+>/g, ''); }
  function announce(text) {
    var now = Date.now();
    if (now - lastSr > 3500) { elSr.textContent = text; lastSr = now; return; }
    srPending = text;
    setTimeout(function () { if (srPending) { elSr.textContent = srPending; srPending = null; lastSr = Date.now(); } }, 3600 - (now - lastSr));
  }
  function setPills() {
    pills.forEach(function (p) { if (!p) return; p.textContent = playing ? 'Active' : 'Paused'; p.className = 'pill' + (!reduce && !playing ? ' paused' : ''); });
  }
  function show(i, forward) {
    idx = ((i % N) + N) % N; steps += forward ? 1 : -1; if (steps < 0) steps = 0; evT = 0;
    var ev = EVENTS[idx];
    Object.keys(nodes).forEach(function (id) { nodes[id].g.classList.toggle('active', id === ev.s); });
    Object.keys(edges).forEach(function (id) { edges[id].path.classList.toggle('on', ev.hl.indexOf(id) > -1); });
    var row = ROW_OF[ev.s];
    Object.keys(rows).forEach(function (k) { rows[k].classList.toggle('work', k === row); rows[k].querySelector('dd').textContent = k === row ? 'Working' : 'Ready'; });
    elTag.textContent = tagOf(ev.s); elNow.innerHTML = '';
    elNow.appendChild(elTag); elNow.insertAdjacentHTML('beforeend', ' ' + ev.text);
    if (!reduce) { elNow.classList.remove('fresh'); void elNow.offsetWidth; elNow.classList.add('fresh'); }
    if (forward && ev.d) { ['proc', 'rej', 'anom', 'fault', 'chk', 'ok'].forEach(function (k) { if (ev.d[k]) target[k] += ev.d[k]; }); if (reduce) paintCounters(true); }
    if (reduce && forward) { target.proc += 48 * (ev.s === 'store' ? 6 : 0); if (ev.kind === 'bad') target.rej += 2; paintCounters(true); }
    if (!reduce && forward) {
      var n = ev.n || 4;
      for (var j = 0; j < n; j++) spawn(ev.r[j % Math.max(1, ev.r.length)] || [], ev.kind, j * 0.28);
      parts = parts.filter(function (p) { return p.route.length; });
    }
    if (scroller && scroller.scrollWidth > scroller.clientWidth + 4) {
      var px = scroller.scrollWidth / 1000 * nodes[ev.s].def.x;
      scroller.scrollTo({ left: Math.max(0, px - scroller.clientWidth / 2), behavior: reduce ? 'auto' : 'smooth' });
    }
    announce(tagOf(ev.s) + '. ' + plain(ev.text));
  }
  function setPlaying(on) {
    playing = on; evT = 0; setPills();
    var label = on ? 'Pause animation' : 'Play animation';
    bPlay.setAttribute('aria-label', label); bPlay.setAttribute('title', label); bPlay.setAttribute('aria-pressed', on ? 'false' : 'true');
    icPause.hidden = !on; icPlay.hidden = on;
  }
  bPlay.addEventListener('click', function () { setPlaying(!playing); });
  setPills();

  // ---------------------------------------------------------------- start
  show(0, true);
  if (reduce) {
    paintRods(0, true); paintGauges(0, true); paintCounters(true);
    setInterval(function () { if (playing) show(idx + 1, true); }, 7000);     // no movement: only the words change
    return;
  }
  var last = performance.now(), tAll = 0, lastPaint = 0;
  function frame(now) {
    var dt = Math.min(0.1, (now - last) / 1000); last = now; tAll += dt;
    if (playing) {
      evT += dt * 1000;
      if (evT >= EVENT_MS) show(idx + 1, true);
      spawnBackground(dt);
    }
    stepParticles(playing ? dt : 0);
    paintCounters(false);
    if (now - lastPaint > 45) { lastPaint = now; if (playing || tAll < 3) { paintRods(tAll, false); paintGauges(tAll, false); } }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();
