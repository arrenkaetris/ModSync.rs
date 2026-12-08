// Restore saved light/dark appearance before the page paints.
(function () {
  var root = document.documentElement;
  try {
    var saved = localStorage.getItem('modsync-site-theme');
    if (saved === 'light' || saved === 'dark') root.dataset.theme = saved;
  } catch (e) {}
  var light = root.dataset.theme === 'light';
  document.querySelector('meta[name="theme-color"]').content = light ? '#f5f0e6' : '#14110d';
})();
