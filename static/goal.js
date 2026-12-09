// Shared daily-goal widget. Owns the day boundary and the bar rendering so the
// kanji goal and the passage goal cannot drift apart.
(function () {
  // Date string YYYY-MM-DD in the user's local tz, with 4 AM rollover.
  function logicalDateOf(iso) {
    if (!iso) return null;
    const d = new Date(new Date(iso).getTime() - 4 * 60 * 60 * 1000);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function logicalToday() {
    return logicalDateOf(new Date().toISOString());
  }

  // Paints the count / bar / status trio used by both trackers.
  function renderGoalBar({ countEl, barEl, statusEl, count, goal, doneText, todoText }) {
    const pct = Math.min(100, (count / goal) * 100);
    if (countEl) countEl.textContent = `${count} / ${goal}`;
    if (barEl) barEl.style.width = pct + '%';
    const hit = count >= goal;
    if (barEl) barEl.style.background = hit ? '#5ab85a' : 'var(--accent)';
    if (statusEl) {
      statusEl.textContent = hit
        ? (doneText ? doneText(count, goal) : `✓ goal hit (+${count - goal} extra)`)
        : (todoText ? todoText(count, goal) : `${goal - count} more to hit goal`);
      statusEl.style.color = hit ? '#5ab85a' : 'var(--muted)';
    }
    return hit;
  }

  // Markup for a goal card, matching the kanji tracker's treatment exactly.
  function goalCardHTML(id, label) {
    return `
    <div id="${id}" style="padding:10px 14px;background:var(--surface);border:1px solid var(--border);border-radius:10px">
      <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
        <div style="font-size:0.7rem;text-transform:uppercase;letter-spacing:0.08em;color:var(--muted)">${label}</div>
        <div id="${id}-count" style="font-size:0.95rem;font-weight:700;color:var(--text)">—</div>
        <div id="${id}-status" style="font-size:0.75rem;color:var(--muted);margin-left:auto"></div>
      </div>
      <div style="height:4px;background:var(--bg);border-radius:2px;overflow:hidden;margin-top:6px">
        <div id="${id}-bar" style="height:100%;width:0%;background:var(--accent);border-radius:2px;transition:width 0.3s ease,background 0.3s ease"></div>
      </div>
      <div id="${id}-sub" style="font-size:0.72rem;color:var(--muted);margin-top:6px"></div>
    </div>`;
  }

  // Daily kanji unlock target. The one definition — the kanji page's banner and
  // the goal dock both read it.
  const KANJI_DAILY_GOAL = 30;

  window.Goal = { logicalDateOf, logicalToday, renderGoalBar, goalCardHTML, KANJI_DAILY_GOAL };
})();
