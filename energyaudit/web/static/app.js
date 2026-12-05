// THEME BUTTON. Clicking it flips the page between light and dark, and remembers the choice in the browser (localStorage).
// The try/catch makes it harmless if the browser blocks storage (private windows). Kept in its own file because the
// Content-Security-Policy forbids inline scripts.
(function () {
  var b = document.getElementById('theme-toggle');
  if (b) b.addEventListener('click', function () {
    var cur = document.documentElement.getAttribute('data-theme');
    if (!cur) cur = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    var next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem('ea-theme', next); } catch (e) {}
  });
})();

// A drop-down marked data-autosubmit sends its form as soon as a choice is made (used for the meter list on the daily report,
// which has too many meters for tabs). Without JavaScript the Show button next to it does the same thing.
document.querySelectorAll('select[data-autosubmit]').forEach(function (sel) {
  sel.addEventListener('change', function () { if (sel.form) sel.form.submit(); });
});

// "Back" goes to the page the person came from (if that was this site); with no earlier page it follows the link, which names a sensible parent.
document.querySelectorAll('a[data-back]').forEach(function (a) {
  a.addEventListener('click', function (e) {
    var ref = document.referrer || '';
    if (window.history.length > 1 && ref.indexOf(window.location.origin) === 0 && ref !== window.location.href) { e.preventDefault(); window.history.back(); }
  });
});
