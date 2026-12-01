// RUNS BEFORE THE PAGE IS DRAWN (loaded in the head): reads the saved theme and applies it immediately, so a dark-mode visitor never sees a flash of light. Falls back silently to light if storage is unavailable.
(function () {
  try { var t = localStorage.getItem('ea-theme'); if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t); } catch (e) {}
})();
