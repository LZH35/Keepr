/* Lucian UX/UI Prompt #219 · MIT License (c) 2026 Seokwoooo · https://lucianlabs.dev/uxui-prompt/#219 */
(function () {
  'use strict';
  var root = document.documentElement;
  var mq = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  var wantDark = root.classList.contains('dark');

  function reduced() {
    return (mq && mq.matches) || root.classList.contains('reduce-motion');
  }

  function syncPressed() {
    var dark = root.classList.contains('dark');
    var sb = document.querySelector('[data-sys="dark"]');
    if (sb) sb.setAttribute('aria-pressed', dark ? 'true' : 'false');
    document.querySelectorAll('#stThemeSeg [data-theme]').forEach(function (b) {
      b.setAttribute('aria-pressed', (b.dataset.theme === 'dark') === dark ? 'true' : 'false');
    });
  }

  function commit(dark) {
    root.classList.toggle('dark', dark);
    try { rememberLayout('theme', dark ? 'dark' : 'light'); } catch (e) {}
    try { syncLayout(); } catch (e) {}
    try { stSyncTheme(); } catch (e) {}
    syncPressed();
  }

  function setTheme(dark, anchor) {
    dark = !!dark;
    if (wantDark === dark) return;
    wantDark = dark;
    anchor = anchor || document.querySelector('[data-sys="dark"]') || document.body;

    if (reduced() || typeof document.startViewTransition !== 'function') {
      commit(dark);
      try { anchor.focus({preventScroll:true}); } catch (e) {}
      return;
    }

    var r = anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : {left:0, top:0, width:0, height:0};
    var x = r.left + r.width / 2;
    var y = r.top + r.height / 2;
    var radius = Math.ceil(Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y)));

    var vt;
    try {
      vt = document.startViewTransition(function () { commit(dark); });
    } catch (e) {
      commit(dark);
      return;
    }
    vt.ready.then(function () {
      // Drop the default cross-fade: the u219 reveal is the circular clip-path only.
      document.getAnimations().forEach(function (a) {
        var p = a.effect && a.effect.pseudoElement;
        if (p && p.indexOf('view-transition') !== -1) a.cancel();
      });
      root.animate(
        { clipPath: ['circle(0px at ' + x + 'px ' + y + 'px)', 'circle(' + radius + 'px at ' + x + 'px ' + y + 'px)'] },
        { duration: 700, easing: 'cubic-bezier(.65,0,.35,1)', fill: 'both', pseudoElement: '::view-transition-new(root)' }
      );
      try { anchor.focus({preventScroll:true}); } catch (e) {}
    }).catch(function () {});
    vt.finished.catch(function () {});
  }

  window.u219SetTheme = setTheme;
  window.u219ToggleTheme = function (anchor) { setTheme(!wantDark, anchor); };

  syncPressed();
  try { new MutationObserver(syncPressed).observe(root, {attributes:true, attributeFilter:['class']}); } catch (e) {}
})();
