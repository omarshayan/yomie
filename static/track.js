// Active-time + review-time tracking. Included on every page.
(function () {
  let activeMs = 0;
  let reviewMs = 0;
  let visStart = document.hidden ? null : Date.now();

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (visStart) { activeMs += Date.now() - visStart; visStart = null; }
      flush(true);
    } else {
      visStart = Date.now();
    }
  });

  function flush(beacon) {
    if (visStart) { activeMs += Date.now() - visStart; visStart = Date.now(); }
    const a = Math.round(activeMs / 1000);
    const r = Math.round(reviewMs / 1000);
    if (a < 1 && r < 1) return;
    activeMs = 0; reviewMs = 0;
    const body = JSON.stringify({ active_seconds: a, review_seconds: r });
    if (beacon && navigator.sendBeacon) {
      navigator.sendBeacon('/api/stats/pulse', new Blob([body], { type: 'application/json' }));
    } else {
      fetch('/api/stats/pulse', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body, keepalive: true }).catch(() => {});
    }
  }

  setInterval(() => flush(false), 30000);
  window.addEventListener('beforeunload', () => flush(true));

  // Called by review.html per card: window._addReviewMs(ms)
  window._addReviewMs = (ms) => { reviewMs += ms; };

  // Decorate review nav links with due-count badges
  function decorateNav() {
    fetch('/api/review/stats').then(r => r.json()).then(s => {
      const map = {
        '/review.html?type=kanji': s.kanji_due || 0,
        '/review.html?type=vocab': s.vocab_due || 0,
      };
      document.querySelectorAll('.nav-link').forEach(a => {
        const href = a.getAttribute('href');
        const n = map[href];
        a.querySelectorAll('.nav-badge').forEach(el => el.remove());
        if (n > 0) a.insertAdjacentHTML('beforeend', `<span class="nav-badge">${n}</span>`);
      });
    }).catch(() => {});
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', decorateNav);
  } else {
    decorateNav();
  }
})();
