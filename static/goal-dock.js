// Goal dock — today's goals, visible on every page.
//
//   Kanji    unlocked today / Goal.KANJI_DAILY_GOAL
//   Words    added today from any passage / the gate (8, or 4 for a variation)
//   Reviews  done today / (done + still due)  — the bar fills as the queue empties
//   Drills   rounds finished today / 2, plus the 30-day plan (N of 8 comfortable)
//
// Bottom-left, fixed. Expanded as a small card when the window has room for it
// beside the content, otherwise a compact pill; clicking the toggle overrides that
// and the choice is remembered. Numbers come from GET /api/goals/today, refreshed
// on load, when the tab regains focus, once a minute, and whenever a page calls
// GoalDock.refresh() after something that moves a goal (unlock, add word, rate).
// Requires goal.js (for KANJI_DAILY_GOAL) loaded first.
//
// Recovery mode (data.recovery set): only goals that can actually be met today.
// Reviews = today's released share; Kanji only once new_kanji_per_day is ramped
// above 0; no word gate, no drill rounds, no streak — banked days instead, which
// a missed day can't take away.
(function () {
  if (window.GoalDock || location.pathname.endsWith('/login.html')) return;

  const WIDE = 1200;        // below this the card would sit on top of page content
  const KEY = 'goalDock.expanded';
  const GREEN = '#5ab85a';

  const css = `
  #goal-dock { position: fixed; left: 14px; bottom: 14px; z-index: 90; font-family: var(--ui);
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    box-shadow: 0 6px 22px rgba(0,0,0,.35); color: var(--text); user-select: none;
    transition: bottom .2s ease; }
  #goal-dock .gd-card { width: 212px; padding: 10px 12px 11px; }
  #goal-dock .gd-head { display: flex; align-items: center; margin-bottom: 4px; }
  #goal-dock .gd-title { font-size: .62rem; text-transform: uppercase; letter-spacing: .1em;
    color: var(--muted); font-weight: 600; flex: 1; }
  #goal-dock .gd-toggle { background: none; border: none; color: var(--muted); cursor: pointer;
    font-size: .9rem; line-height: 1; padding: 2px 4px; border-radius: 5px; }
  #goal-dock .gd-toggle:hover { color: var(--text); background: var(--bg); }
  #goal-dock a.gd-row { display: block; padding: 5px 4px 4px; margin: 0 -4px; border-radius: 7px; }
  #goal-dock a.gd-row:hover { background: var(--bg); }
  #goal-dock .gd-line { display: flex; align-items: baseline; gap: 6px; }
  #goal-dock .gd-label { font-size: .74rem; color: var(--muted); flex: 1; }
  #goal-dock .gd-val { font-size: .8rem; font-weight: 700; font-variant-numeric: tabular-nums; }
  #goal-dock .gd-val.done { color: ${GREEN}; }
  #goal-dock .gd-track { height: 4px; background: var(--bg); border-radius: 2px; overflow: hidden; margin-top: 4px; }
  #goal-dock .gd-fill { height: 100%; width: 0; border-radius: 2px; background: var(--accent);
    transition: width .35s ease, background .35s ease; }
  #goal-dock .gd-foot { font-size: .66rem; color: var(--muted); margin-top: 6px; }
  #goal-dock .gd-early { margin-top: 8px; width: 100%; padding: 5px 8px; font: inherit; font-size: .72rem;
    background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; cursor: pointer; }
  #goal-dock .gd-early:hover { border-color: var(--accent); }
  #goal-dock .gd-pill { display: flex; align-items: center; gap: 10px; padding: 7px 10px;
    cursor: pointer; border: none; background: none; color: inherit; font: inherit; }
  #goal-dock .gd-mini { display: flex; flex-direction: column; align-items: center; gap: 3px; min-width: 30px; }
  #goal-dock .gd-mini-val { font-size: .7rem; font-weight: 700; font-variant-numeric: tabular-nums; }
  #goal-dock .gd-mini-val.done { color: ${GREEN}; }
  #goal-dock .gd-mini .gd-track { width: 30px; margin: 0; height: 3px; }
  #goal-dock .gd-mini-lab { font-size: .56rem; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  @media print { #goal-dock { display: none; } }`;

  let data = null;
  let expanded = defaultExpanded();

  function defaultExpanded() {
    try {
      const v = localStorage.getItem(KEY);
      if (v !== null) return v === '1';
    } catch (e) { /* storage blocked — fall back to width */ }
    return window.innerWidth >= WIDE;
  }

  function reviewsGoal() {
    const revTotal = data.reviews_done + data.reviews_due;
    return { key: 'reviews', label: data.recovery ? "Today's reviews" : 'Reviews', short: 'reviews',
      href: '/review.html',
      pct: revTotal ? data.reviews_done / revTotal : 1, done: data.reviews_due === 0,
      val: data.reviews_due === 0 ? '✓ done' : `${data.reviews_due} left`,
      mini: data.reviews_due === 0 ? '✓' : `${data.reviews_due}` };
  }

  function recoveryGoals() {
    const r = data.recovery;
    const g = [reviewsGoal()];
    if (r.new_kanji_per_day > 0) {
      g.push({ key: 'kanji', label: 'New kanji', short: 'kanji', href: '/kanji.html',
        pct: data.kanji_today / r.new_kanji_per_day, done: data.kanji_today >= r.new_kanji_per_day,
        val: `${data.kanji_today}/${r.new_kanji_per_day}`, mini: `${data.kanji_today}` });
    }
    return g;
  }

  function goals() {
    if (!data) return null;
    if (data.recovery) return recoveryGoals();
    const kGoal = (window.Goal && Goal.KANJI_DAILY_GOAL) || 25;
    const p = data.passage || {};
    return [
      { key: 'kanji', label: 'Kanji', short: 'kanji', href: '/kanji.html',
        pct: data.kanji_today / kGoal, done: data.kanji_today >= kGoal,
        val: `${data.kanji_today}/${kGoal}`, mini: `${data.kanji_today}` },
      // Words added today from any passage — a running count like the others.
      { key: 'passage', label: 'Words today', short: 'words',
        href: p.passage_id ? `/passage.html?id=${p.passage_id}` : '/',
        pct: p.completed ? 1 : (p.min_words ? p.words_added / p.min_words : 0),
        done: !!p.completed,
        val: `${p.words_added}/${p.min_words}`,
        mini: `${p.words_added}/${p.min_words}` },
      reviewsGoal(),
      ...(data.drills ? [{
        key: 'drills', label: 'Drill rounds', short: 'drills', href: '/drills.html',
        pct: data.drills.rounds_today / data.drills.daily_rounds,
        done: data.drills.rounds_today >= data.drills.daily_rounds,
        val: `${data.drills.rounds_today}/${data.drills.daily_rounds}`,
        mini: `${data.drills.rounds_today}/${data.drills.daily_rounds}` }] : []),
    ];
  }

  function normalFoot() {
    const streak = data.passage.streak;
    return `${data.drills ? `<div class="gd-foot">Drill plan: ${data.drills.comfortable}/${data.drills.targets_total} comfortable ·
          day ${Math.min(data.drills.plan_day, data.drills.plan_days)}/${data.drills.plan_days}${data.drills.on_pace ? '' : ' · <span style="color:#f0a030">behind pace</span>'}</div>` : ''}
        <div class="gd-foot">${streak ? `🔥 ${streak}-day passage streak` : 'Finish a passage to start a streak'}</div>`;
  }

  function recoveryFoot() {
    const r = data.recovery;
    const n = x => x.toLocaleString('en-US');
    const backlog = r.held
      ? `Catching up: ${n(r.held)} queued · ~${r.days_left} day${r.days_left === 1 ? '' : 's'}`
      : r.rtk_left
        ? `RTK: ${n(r.rtk_left)} to go · ${r.rtk_days} day${r.rtk_days === 1 ? '' : 's'} left`
        : r.rtk_left === 0 ? 'RTK complete ✓' : 'Backlog cleared ✓';
    const banked = r.days_cleared
      ? `${r.days_cleared} day${r.days_cleared === 1 ? '' : 's'} cleared`
      : 'Finish today’s reviews to bank a day';
    return `<div class="gd-foot">${backlog}</div><div class="gd-foot">${banked}</div>`;
  }

  const bar = (pct, done) =>
    `<div class="gd-track"><div class="gd-fill" style="width:${Math.min(100, Math.max(0, pct * 100))}%;` +
    `background:${done ? GREEN : 'var(--accent)'}"></div></div>`;

  function render() {
    const el = document.getElementById('goal-dock');
    const g = goals();
    if (!el || !g) return;
    if (expanded) {
      el.innerHTML = `<div class="gd-card">
        <div class="gd-head"><div class="gd-title">Today</div>
          <button class="gd-toggle" title="Minimise" aria-label="Minimise goals">–</button></div>
        ${g.map(x => `<a class="gd-row" href="${x.href}">
          <div class="gd-line"><span class="gd-label">${x.label}</span>
            <span class="gd-val${x.done ? ' done' : ''}">${x.val}</span></div>
          ${bar(x.pct, x.done)}</a>`).join('')}
        ${data.recovery ? recoveryFoot() : normalFoot()}
        ${data.can_start_early ? `<button class="gd-early" onclick="GoalDock.startEarly(this)">Up early? Start tomorrow now</button>` : ''}
      </div>`;
    } else {
      el.innerHTML = `<button class="gd-pill" title="Today's goals — click to expand" aria-label="Expand goals">
        ${g.map(x => `<div class="gd-mini">
          <span class="gd-mini-val${x.done ? ' done' : ''}">${x.mini}</span>
          ${bar(x.pct, x.done)}
          <span class="gd-mini-lab">${x.short}</span></div>`).join('')}
      </button>`;
    }
    el.querySelector('.gd-toggle, .gd-pill').addEventListener('click', e => {
      e.preventDefault();
      expanded = !expanded;
      try { localStorage.setItem(KEY, expanded ? '1' : '0'); } catch (err) {}
      render();
    });
    place();
  }

  // Sit above anything else pinned to the bottom edge (the passage goal footer).
  function place() {
    const el = document.getElementById('goal-dock');
    if (!el) return;
    let lift = 14;
    const footer = document.getElementById('goal-footer');
    if (footer && getComputedStyle(footer).display !== 'none') lift += footer.offsetHeight;
    el.style.bottom = lift + 'px';
  }

  let inflight = false;
  async function refresh() {
    if (inflight) return;
    inflight = true;
    try {
      const r = await fetch('/api/goals/today');
      const d = r.ok ? await r.json() : null;
      // Render only a real goals payload — an error body or {} would print "undefined".
      if (d && typeof d.kanji_today === 'number' && d.passage) { data = d; render(); }
    } catch (e) { /* the dock is additive — never break the page */ }
    finally { inflight = false; }
  }

  // Between midnight and 4 AM: begin the new day now (POST /api/day/start-early).
  async function startEarly(btn) {
    if (btn) btn.disabled = true;
    const r = await fetch('/api/day/start-early', {method: 'POST'}).catch(() => null);
    if (r && r.ok) location.reload();
    else if (btn) { btn.disabled = false; btn.textContent = 'Could not start the day — try again'; }
  }

  let soon = null;
  function refreshSoon() {             // coalesce bursts (rating cards quickly)
    clearTimeout(soon);
    soon = setTimeout(refresh, 800);
  }

  function mount() {
    const style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);
    const el = document.createElement('div');
    el.id = 'goal-dock';
    document.body.appendChild(el);
    refresh();
    setInterval(refresh, 60000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
    window.addEventListener('resize', place);
    // The passage footer appears after its own fetch — re-place when it does.
    const footer = document.getElementById('goal-footer');
    if (footer && window.MutationObserver) {
      new MutationObserver(place).observe(footer, { attributes: true, attributeFilter: ['style'] });
    }
  }

  window.GoalDock = { refresh, refreshSoon, startEarly };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
  else mount();
})();
