// Front page animation. The diagram is plain SVG; this script only (1) highlights one stage at a time, (2) shows the data
// "packets" on the arrow leaving that stage, (3) shows the matching caption, and (4) lets the visitor pause, step or jump.
// Without this script the captions are a normal numbered list and the packets move on every arrow: nothing is lost.
(function () {
  var svg = document.getElementById('dg');
  var caps = Array.prototype.slice.call(document.querySelectorAll('#fl-captions li'));
  if (!svg || !caps.length) return;
  var nodes = {}; svg.querySelectorAll('.node').forEach(function (n) { nodes[n.getAttribute('data-step')] = n; });
  var links = {}; svg.querySelectorAll('.link').forEach(function (l) { links[l.getAttribute('data-link')] = l; });
  // Which arrow carries the data away from each stage (stage 10 is the end of the line).
  var outLink = { 1: '1', 2: '2', 3: '3', 4: '4', 5: '5', 6: '6', 7: '7', 8: '8', 9: '9' };
  var N = caps.length, cur = 1, timer = null, playing = true;
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var play = document.getElementById('fl-play'), count = document.getElementById('fl-count'), dots = document.getElementById('fl-dots');
  svg.parentNode.classList.add('js'); svg.classList.add('js'); document.querySelector('.story').classList.add('js');

  for (var i = 1; i <= N; i++) {
    var b = document.createElement('button'); b.type = 'button'; b.setAttribute('aria-label', 'Go to step ' + i); b.dataset.step = i; dots.appendChild(b);
  }
  function show(n) {
    cur = ((n - 1 + N) % N) + 1;
    Object.keys(nodes).forEach(function (k) { nodes[k].classList.toggle('active', +k === cur); });
    Object.keys(links).forEach(function (k) { links[k].classList.toggle('on', outLink[cur] === k); });
    caps.forEach(function (c) { c.classList.toggle('active', +c.getAttribute('data-step') === cur); });
    dots.querySelectorAll('button').forEach(function (d) { if (+d.dataset.step === cur) d.setAttribute('aria-current', 'step'); else d.removeAttribute('aria-current'); });
    count.textContent = 'Step ' + cur + ' of ' + N;
  }
  function tick() { show(cur + 1); }
  function start() { stop(); timer = setInterval(tick, 5200); playing = true; play.textContent = 'Pause'; play.setAttribute('aria-pressed', 'true'); if (svg.unpauseAnimations) svg.unpauseAnimations(); }
  function stop() { if (timer) clearInterval(timer); timer = null; playing = false; play.textContent = 'Play'; play.setAttribute('aria-pressed', 'false'); }
  function jump(n) { show(n); if (playing) start(); }

  document.getElementById('fl-next').addEventListener('click', function () { jump(cur + 1); });
  document.getElementById('fl-prev').addEventListener('click', function () { jump(cur - 1); });
  play.addEventListener('click', function () { if (playing) stop(); else start(); });
  dots.addEventListener('click', function (e) { var s = e.target.dataset && e.target.dataset.step; if (s) jump(+s); });
  Object.keys(nodes).forEach(function (k) {
    nodes[k].addEventListener('click', function () { jump(+k); });
    nodes[k].addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); jump(+k); } });
  });
  show(1);
  // People who ask their system for less motion get the step-by-step view without the auto-advance or moving packets.
  if (reduce) { stop(); if (svg.pauseAnimations) svg.pauseAnimations(); } else { start(); }
})();
