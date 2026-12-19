// Loaded before anything is drawn, as a plain script. (The page's policy allows no script inside it.)
// Resolve the theme before first paint so there is no flash.
(function () {
  var pref = 'system';
  try { pref = JSON.parse(localStorage.getItem('wardroom.theme') || '"system"'); } catch (e) {}
  var dark = pref === 'dark' || (pref !== 'light' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
})();
