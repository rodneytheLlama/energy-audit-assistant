// THE DASHBOARD'S DATE CONTROLS (no inline scripts are allowed, so this is its own file).
// WHERE THIS FITS: the page is first drawn by the server for one day (default: the newest). These controls ask /home/data?day=... for the
// figures of another day and move every drawing on the page to them: bars grow or shrink, the gauge needle swings, numbers count,
// the progress ticks light up. Nothing is calculated here: all figures and sentences arrive ready-made from the same code that drew the page.
// Without JavaScript the buttons are ordinary links to /home?day=..., so the page still works.
(function () {
  var nav = document.getElementById('daynav');
  if (!nav) return;
  var API = nav.getAttribute('data-api');
  var DAYS = (nav.getAttribute('data-days') || '').split(',').filter(Boolean);
  var INDEX = {}; DAYS.forEach(function (d, i) { INDEX[d] = i; });
  var BASE = location.pathname;
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var DUR = 950;

  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var clamp = function (x, a, b) { return Math.max(a, Math.min(b, x)); };
  var ease = function (t) { return 1 - Math.pow(1 - t, 3); };                       // fast start, soft landing
  var easeIO = function (t) { return t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; };
  var fmt0 = function (v) { return Math.round(v).toLocaleString('en-US'); };

  // ---- the things that move, found once ----
  var sticks = $$('svg.sticks .stick');
  var stickSvg = $('svg.sticks');
  var SH = stickSvg ? stickSvg.viewBox.baseVal.height : 270;                         // same drawing rules as charts.stick_bars
  var gauge = $('svg.gauge');
  var GW = { cx: 130, cy: 128, r: 104 };                                             // same geometry as charts.gauge
  var fillSvg = $('svg.fillbox');
  var FH = fillSvg ? parseFloat(fillSvg.getAttribute('data-h')) : 150;
  var fills = fillSvg ? $$('g', fillSvg) : [];
  var ticks = $$('svg.tickbar .tp');
  var strip = $$('#dn-strip .sb');
  var range = $('#dn-range'), input = $('#dn-input');

  // ---- current drawn state (what is on screen right now; an animation starts from here, even if the last one was cut short) ----
  var st = {
    bars: sticks.map(function (l) { return parseFloat(l.getAttribute('y1')) - parseFloat(l.getAttribute('y2')); }),
    gaugeFrac: 0, gaugeVal: 0, gaugeMax: 1,
    nums: {},
    fills: fills.map(function (g) { var r = $('.fb-fill', g); return r ? parseFloat(r.getAttribute('height')) / FH * 100 : 0; }),
    ticks: ticks.filter(function (t) { return t.classList.contains('on'); }).length
  };
  if (gauge) {
    var v = $('[data-g="val"]', gauge), m = $('[data-g="max"]', gauge);
    st.gaugeVal = v ? parseFloat(v.textContent.replace(/,/g, '')) || 0 : 0;
    st.gaugeMax = m ? parseFloat(m.textContent.replace(/,/g, '')) || 1 : 1;
    st.gaugeFrac = clamp(st.gaugeVal / st.gaugeMax, 0, 1);
  }
  $$('[data-n]').forEach(function (e) { st.nums[e.getAttribute('data-n')] = parseFloat(e.textContent.replace(/,/g, '')) || 0; });

  // ---- drawing helpers ----
  function pt(f, rad) { var a = Math.PI * (1 - f); return [GW.cx + rad * Math.cos(a), GW.cy - rad * Math.sin(a)]; }
  function drawGauge(frac, val) {
    if (!gauge) return;
    var p0 = pt(0, GW.r), pe = pt(frac, GW.r), pn = pt(frac, GW.r - 14);
    var arc = $('.g-arc', gauge);
    if (arc) arc.setAttribute('d', 'M' + p0[0].toFixed(1) + ',' + p0[1].toFixed(1) + (frac > 0.003 ? ' A' + GW.r + ',' + GW.r + ' 0 0 1 ' + pe[0].toFixed(1) + ',' + pe[1].toFixed(1) : ' L' + p0[0].toFixed(1) + ',' + p0[1].toFixed(1)));
    var nd = $('.g-needle', gauge);
    if (nd) { nd.setAttribute('x2', pn[0].toFixed(1)); nd.setAttribute('y2', pn[1].toFixed(1)); }
    var gv = $('[data-g="val"]', gauge);
    if (gv) gv.textContent = fmt0(val);
  }
  function drawBar(i, h) { var l = sticks[i], y1 = parseFloat(l.getAttribute('y1')); l.setAttribute('y2', (y1 - h).toFixed(1)); }
  function drawFill(i, pct) {
    var g = fills[i]; if (!g) return;
    var fh = Math.max(4, FH * Math.min(100, pct) / 100);
    var r = $('.fb-fill', g), t = $('.fb-val', g);
    r.setAttribute('y', (FH - fh).toFixed(1)); r.setAttribute('height', fh.toFixed(1));
    t.setAttribute('y', (FH - fh / 2 + 5).toFixed(1)); t.textContent = Math.round(pct) + '%';
  }
  function drawTicks(on) { ticks.forEach(function (t, i) { var o = i < on; t.classList.toggle('on', o); t.classList.toggle('off', !o); }); }
  function drawNum(key, v) { $$('[data-n="' + key + '"]').forEach(function (e) { e.textContent = fmt0(v); }); }

  // ---- text swap: the old words fade out, the new ones fade in ----
  function setText(e, txt) {
    if (e.textContent === txt) return;
    if (reduce) { e.textContent = txt; return; }
    e.classList.add('dn-swap');
    setTimeout(function () { e.textContent = txt; e.classList.remove('dn-swap'); }, 140);
  }

  // ---- one animation at a time; a new request starts from wherever the last one had got to ----
  var raf = 0;
  function animate(target) {
    cancelAnimationFrame(raf);
    var from = { bars: st.bars.slice(), frac: st.gaugeFrac, val: st.gaugeVal, nums: Object.assign({}, st.nums), fills: st.fills.slice(), ticks: st.ticks };
    function frame(e) {                                                               // e = 0..1 of the whole animation
      var time = e * DUR;
      st.bars = from.bars.map(function (h0, i) {
        var delay = i / Math.max(1, from.bars.length) * 300;                         // a wave left to right across the day
        var k = ease(clamp((time - delay) / 620, 0, 1));
        var h = h0 + (target.bars[i] - h0) * k; drawBar(i, h); return h;
      });
      var kg = easeIO(clamp(e * 1.05, 0, 1));
      st.gaugeFrac = from.frac + (target.frac - from.frac) * kg;
      st.gaugeVal = from.val + (target.val - from.val) * kg;
      drawGauge(st.gaugeFrac, st.gaugeVal);
      var kn = ease(e);
      Object.keys(target.nums).forEach(function (k2) {
        var a = from.nums[k2] || 0; st.nums[k2] = a + (target.nums[k2] - a) * kn; drawNum(k2, st.nums[k2]);
      });
      st.fills = from.fills.map(function (p0, i) { var p = p0 + (target.fills[i] - p0) * ease(clamp(e * 1.1, 0, 1)); drawFill(i, p); return p; });
      st.ticks = Math.round(from.ticks + (target.ticks - from.ticks) * easeIO(e)); drawTicks(st.ticks);
    }
    if (reduce) { frame(1); return; }
    var t0 = performance.now();
    (function step(now) {
      var e = clamp((now - t0) / DUR, 0, 1);
      frame(e);
      if (e < 1) raf = requestAnimationFrame(step);
    })(t0);
  }

  // ---- apply one day's figures ----
  var cur = nav.getAttribute('data-start') || null;
  function apply(p) {
    cur = p.day;
    // sentences
    $$('[data-t]').forEach(function (e) { var k = e.getAttribute('data-t'); if (p.t[k] !== undefined) setText(e, p.t[k]); });
    // things that appear or disappear
    var show = { live: p.show.live, pct: p.show.pct, nopct: !p.show.pct };
    $$('[data-show]').forEach(function (e) { e.hidden = !show[e.getAttribute('data-show')]; });
    // bars
    var vals = p.load, vmax = Math.max.apply(null, vals.filter(function (v) { return v !== null; }).concat([1]));
    var bars = vals.map(function (v, i) {
      var l = sticks[i]; if (!l) return 0;
      var gap = v === null; l.classList.toggle('gap', gap);
      var ti = l.querySelector('title'); if (ti) ti.textContent = p.load_labels[i] + (gap ? ': no reading' : ': ' + fmt0(v) + ' kW');
      return gap ? 6 : Math.max(3, (SH - 18) * v / vmax);
    });
    var hdr = $('#h-load'); if (stickSvg) stickSvg.setAttribute('aria-label', hdr ? p.t.load_title : '');
    // gauge
    var gmax = p.n.gauge_max;
    if (gauge) { var me = $('[data-g="max"]', gauge); if (me) me.textContent = fmt0(gmax); }
    // fills
    p.categories.forEach(function (c, i) {
      var g = fills[i]; if (!g) return;
      var lab = $('.fb-lab', g); if (lab) lab.textContent = c.label.slice(0, 14);
      var ti = $('title', g); if (ti) ti.textContent = c.label + ': ' + c.value_text;
    });
    animate({
      bars: bars, frac: clamp(p.n.gauge / gmax, 0, 1), val: p.n.gauge,
      nums: { total_kwh: p.n.total_kwh, month_used: p.n.month_used, flags: p.n.flags },
      fills: fills.map(function (g, i) { return p.categories[i] ? p.categories[i].pct : 0; }),
      ticks: p.month_pct === null || p.month_pct === undefined ? 0 : Math.round(clamp(p.month_pct, 0, 100) / 100 * ticks.length)
    });
    // the day controls
    var idx = INDEX[p.day];
    var ids = { first: DAYS[0], prev: p.nav.prev, last: DAYS[DAYS.length - 1], next: p.nav.next };
    $$('[data-nav]').forEach(function (a) {
      var k = a.getAttribute('data-nav'), to = ids[k], off = !to || to === p.day;
      a.setAttribute('aria-disabled', off ? 'true' : 'false'); if (off) a.removeAttribute('aria-current');
      if (to) a.setAttribute('href', BASE + (k === 'last' ? '' : '?day=' + to));
      a.setAttribute('data-to', to || '');
    });
    $('#dn-last').classList.toggle('is-here', p.nav.is_latest);
    $('#dn-badge').classList.toggle('is-latest', p.nav.is_latest);
    if (input) input.value = p.day;
    if (range) range.value = idx;
    strip.forEach(function (r, i) { r.classList.toggle('on', i === idx); });
    try { history.replaceState(null, '', p.nav.is_latest ? BASE : BASE + '?day=' + p.day); } catch (e) { /* the address bar is a convenience only */ }
  }

  // ---- fetch a day (the newest day is never cached, because its live reading moves) ----
  var seq = 0, cache = {};
  function go(day) {
    if (!day) return;
    var mine = ++seq;
    var hit = cache[day];
    var done = function (p) { if (mine !== seq || !p || p.has_data === false) return; apply(p); };
    if (hit) { done(hit); return; }
    nav.classList.add('is-busy');
    fetch(API + '?day=' + encodeURIComponent(day), { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (p) { if (!p.nav.is_latest) cache[p.day] = p; done(p); })
      .catch(function () { if (mine === seq) { var b = $('#dn-badge'); if (b) setText(b, 'Could not load that day'); } })
      .then(function () { if (mine === seq) nav.classList.remove('is-busy'); });
  }

  // ---- wire the controls ----
  $$('[data-nav]').forEach(function (a) {
    a.addEventListener('click', function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;              // let "open in new tab" work
      ev.preventDefault();
      if (a.getAttribute('aria-disabled') === 'true') return;
      go(a.getAttribute('data-to') || new URL(a.href, location.href).searchParams.get('day') || DAYS[DAYS.length - 1]);
    });
  });
  if (input) {
    input.addEventListener('change', function () { if (input.value) go(input.value); });
    input.closest('form').addEventListener('submit', function (ev) { ev.preventDefault(); if (input.value) go(input.value); });
  }
  if (range) range.addEventListener('input', function () { go(DAYS[parseInt(range.value, 10)]); });
  document.addEventListener('keydown', function (ev) {
    if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
    var t = ev.target, tag = t && t.tagName;
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || (t && t.isContentEditable)) return;
    var map = { ArrowLeft: 'prev', ArrowRight: 'next', Home: 'first', End: 'last' }, k = map[ev.key];
    if (!k) return;
    var a = $('[data-nav="' + k + '"]');
    if (a && a.getAttribute('aria-disabled') !== 'true') { ev.preventDefault(); a.click(); }
  });

  // first paint: tell the buttons where they point (the server already set the links), then fix the "here" marker
  var start = input ? input.value : null;
  $$('[data-nav]').forEach(function (a) {
    var h = a.getAttribute('href') || ''; var m = /[?&]day=([0-9-]+)/.exec(h);
    a.setAttribute('data-to', m ? m[1] : (a.getAttribute('data-nav') === 'last' ? DAYS[DAYS.length - 1] : ''));
  });
  var lastBtn = $('#dn-last'); if (lastBtn && lastBtn.getAttribute('aria-disabled') === 'true') lastBtn.classList.add('is-here');
  // opening animation: the bars rise from nothing the first time the page is drawn, so the wave is seen once before anyone clicks
  if (!reduce && sticks.length) {
    var finalBars = st.bars.slice();
    st.bars = st.bars.map(function () { return 0; }); st.bars.forEach(function (h, i) { drawBar(i, 0); });
    animate({ bars: finalBars, frac: st.gaugeFrac, val: st.gaugeVal, nums: st.nums, fills: st.fills.slice(), ticks: st.ticks });
  }
})();
