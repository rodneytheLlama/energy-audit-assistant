// THEME BUTTON. Clicking it flips the page between light and dark, and remembers the choice in the browser (localStorage).
// The try/catch makes it harmless if the browser blocks storage (private windows). Kept in its own file because the
// Content-Security-Policy forbids inline scripts.
(function () {
  var b = document.getElementById('theme-toggle');
  if (b) b.addEventListener('click', function () {
    var cur = document.documentElement.getAttribute('data-theme');
    if (!cur) cur = 'light';
    var next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem('ea-theme', next); } catch (e) {}
  });
})();
