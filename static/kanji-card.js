// Kanji card — one kanji's review-card back (kanji + stroke order, your primitives,
// story, "as a primitive", next review), shared by every page that shows RTK tags:
//
//   passage.html  inside the word sidebar, with "← word" to return (KanjiCard.html)
//   review.html   as a pop-up over the card (KanjiCard.open)
//   vocab.html    as a pop-up over the list (KanjiCard.open)
//
// A kanji still queued in the recovery backlog offers "Review it today"
// (POST /api/recovery/pull). Data: GET /api/kanji/{c}/data, cached per page.
(function () {
  if (window.KanjiCard) return;

  const css = `
  @font-face { font-family: 'StrokeOrder'; src: url('/fonts/StrokeOrder.ttf') format('truetype'); }
  .kanji-tag.tappable { cursor: pointer; font: inherit; color: inherit; }
  .kanji-tag.tappable:hover { border-color: var(--accent); }
  .kv-back { background: none; border: none; color: var(--muted); cursor: pointer; font: inherit;
    font-size: 0.82rem; padding: 2px 0; margin-bottom: 10px; }
  .kv-back:hover { color: var(--text); }
  .kv-chars { display: flex; justify-content: center; gap: 32px; margin: 4px 0 6px; }
  .kv-chars > div { text-align: center; }
  .kv-big { font-family: var(--jp); font-size: calc(4.2rem * var(--jp-scale, 1.2)); line-height: 1; }
  .kv-big.strokes { font-family: 'StrokeOrder', var(--jp); }
  .kv-label { font-size: 0.6rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; margin-top: 2px; }
  .kv-keyword { text-align: center; font-size: 1.15rem; font-weight: 600; margin-top: 6px; }
  .kv-meta { text-align: center; font-size: 0.78rem; color: var(--muted); margin: 2px 0 10px; }
  .kv-prims { display: flex; flex-wrap: wrap; gap: 6px; justify-content: center; margin-bottom: 10px; }
  .kv-prim { padding: 3px 10px; background: var(--bg); border: 1px solid var(--border);
    border-radius: 20px; font-size: 0.82rem; }
  .kv-section { font-size: 0.66rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted);
    margin: 12px 0 4px; }
  .kv-story { font-size: 0.95rem; line-height: 1.7; background: var(--bg); border-radius: 8px; padding: 10px 12px; }
  .kv-prim-desc { font-size: 0.85rem; line-height: 1.6; color: var(--muted); }
  .kv-status { font-size: 0.8rem; color: var(--muted); margin-top: 14px; display: flex;
    align-items: center; gap: 10px; flex-wrap: wrap; }
  .kv-modal-bg { position: fixed; inset: 0; z-index: 200; background: rgba(0,0,0,.55);
    display: flex; align-items: center; justify-content: center; padding: 16px; }
  .kv-modal { position: relative; width: min(420px, 100%); max-height: calc(100vh - 32px); overflow-y: auto;
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 18px 18px 16px; color: var(--text); text-align: left; user-select: text; }
  .kv-close { position: absolute; top: 8px; right: 10px; background: none; border: none;
    color: var(--muted); font-size: 1.3rem; cursor: pointer; line-height: 1; }
  .kv-close:hover { color: var(--text); }
  .kv-lookups { font-size: 0.78rem; color: var(--muted); margin-top: 6px; }
  .kv-quiz-count { font-size: 0.72rem; color: var(--muted); text-align: center; margin-bottom: 8px; }
  .kv-quiz-words { font-family: var(--jp); font-size: 1rem; }
  .kv-quiz-btns { display: flex; gap: 10px; justify-content: center; margin-top: 16px; flex-wrap: wrap; }
  .kv-key { font-size: 0.68rem; opacity: 0.6; margin-left: 4px; }
  .kv-quiz-empty { text-align: center; color: var(--muted); padding: 18px 4px 4px; line-height: 1.6; }
  .kv-quiz-empty strong { color: var(--text); }`;

  const cache = {};
  const escH = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  async function fetchKanji(c) {
    if (cache[c]) return cache[c];
    try {
      const r = await fetch(`/api/kanji/${encodeURIComponent(c)}/data`);
      if (r.ok) cache[c] = await r.json();
    } catch (e) { /* shown as "could not load" */ }
    return cache[c] || null;
  }

  function statusHTML(d) {
    if (!d.date_unlocked) return 'Not unlocked yet.';
    if (d.held) return `Queued in your catch-up backlog.
      <button class="btn" onclick="event.stopPropagation();KanjiCard.pull('${d.character}', this)">Review it today</button>`;
    if (!d.due_at) return '';
    const days = (new Date(d.due_at) - new Date()) / 86400000;
    return days <= 0.5 ? 'In today’s reviews.'
      : `Next review in ${Math.round(days)} day${Math.round(days) === 1 ? '' : 's'}.`;
  }

  function html(d) {
    const keyword = d.keyword || d.rtk_keyword || '';
    const story = d.story || d.rtk_story || '';
    const prims = d.user_primitives || [];
    const pair = ch => `<div class="kv-chars">
        <div><div class="kv-big">${ch}</div><div class="kv-label">write</div></div>
        <div><div class="kv-big strokes">${ch}</div><div class="kv-label">strokes</div></div></div>`;
    const meta = [d.rtk_index ? `#${d.rtk_index}` : '', d.stroke_count ? `${d.stroke_count} strokes` : '',
                  d.date_unlocked ? '' : 'locked'].filter(Boolean).join(' · ');
    return `
      ${pair(d.character)}
      ${d.alternative_kanji ? `<div class="kv-label" style="text-align:center">alt: ${d.alternative_kanji}</div>${pair(d.alternative_kanji)}` : ''}
      <div class="kv-keyword">${escH(keyword)}</div>
      <div class="kv-meta">${meta}</div>
      ${prims.length ? `<div class="kv-prims">${prims.map(p => `<span class="kv-prim">${escH(p)}</span>`).join('')}</div>` : ''}
      <div class="kv-section">Story</div>
      ${story ? `<div class="kv-story">${story}</div>` : '<div class="kv-prim-desc">No story yet</div>'}
      ${d.primitive_desc ? `<div class="kv-section">As a primitive</div><div class="kv-prim-desc">${escH(d.primitive_desc)}</div>` : ''}
      <div class="kv-status">${statusHTML(d)}</div>
      ${d.lookups ? `<div class="kv-lookups">Looked up while reading ${d.lookups === 1 ? 'once' : d.lookups + ' times'} lately.</div>` : ''}`;
  }

  // A tap on a kanji tag while reading = not recognised in context. One per kanji
  // per passage per day server side; feeds the quiz and the recovery queue order.
  function logLookup(c, passageId, word) {
    delete cache[c];                                  // its lookup count is about to change
    return fetch('/api/kanji/lookup', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({character: c, passage_id: passageId || '', word: word || null}),
    }).catch(() => {});
  }

  async function pull(c, btn) {
    const el = btn && btn.closest('.kv-status');
    const r = await fetch('/api/recovery/pull', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({character: c}),
    }).catch(() => null);
    if (!r || !r.ok) { if (el) el.textContent = 'Could not add it — try again.'; return; }
    if (cache[c]) { cache[c].held = false; cache[c].due_at = new Date().toISOString(); }
    if (el) el.textContent = '✓ Added to today’s reviews.';
    if (window.GoalDock) GoalDock.refresh();
  }

  // Pop-up over the page. Escape, ×, or a click outside closes it; while open it
  // swallows keys so a review page's space/F shortcuts can't rate the card under it.
  let modal = null;
  let onKey = null;                                   // the quiz's keys, while it's open
  let onClose = null;                                 // the quiz's caller, told when it closes
  function close() {
    if (modal) { modal.remove(); modal = null; }
    onKey = null;
    if (onClose) { const f = onClose; onClose = null; f(); }
  }
  function openModal(bodyHTML) {
    close();
    modal = document.createElement('div');
    modal.className = 'kv-modal-bg';
    modal.innerHTML = `<div class="kv-modal"><button class="kv-close" aria-label="Close">×</button>
      <div class="kv-body">${bodyHTML}</div></div>`;
    modal.addEventListener('click', e => {
      e.stopPropagation();
      if (e.target === modal || e.target.closest('.kv-close')) close();
    });
    document.body.appendChild(modal);
    return modal;
  }
  async function open(c) {
    const mine = openModal(`<div class="kv-chars"><div class="kv-big">${escH(c)}</div></div>
      <div class="kv-meta">loading…</div>`);
    const d = await fetchKanji(c);
    if (modal !== mine) return;                       // closed or replaced while loading
    modal.querySelector('.kv-body').innerHTML = d ? html(d) : '<div class="kv-meta">Could not load this kanji.</div>';
  }
  document.addEventListener('keydown', e => {
    if (!modal) return;
    e.stopImmediatePropagation();
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.repeat) { e.preventDefault(); return; }     // a held key is one press
    if (onKey) onKey(e);
  }, true);

  // ── Recognition quiz: the kanji looked up while reading ──
  // Kanji alone → recall the keyword → reveal the card. "Knew it" takes it off the
  // list (until it's looked up again); "Not yet" leaves it on. No SRS scheduling.
  // Keys match the review page: space reveals / knew it, F = not yet.
  async function lookups() {
    try {
      const r = await fetch('/api/kanji/lookups');
      return r.ok ? (await r.json()).items : [];
    } catch (e) { return []; }
  }

  async function quiz(done) {
    const items = await lookups();
    const body = () => modal && modal.querySelector('.kv-body');
    openModal('');
    onClose = done || null;
    if (!items.length) {
      body().innerHTML = `<div class="kv-quiz-empty">Nothing to quiz — no kanji looked up while reading lately.
        <br><br>Tap a kanji on a word card in a passage and it lands here.</div>`;
      return;
    }
    let i = 0, knew = 0, revealed = false, busy = false;
    const mine = modal;
    const show = () => {
      if (modal !== mine) return;
      revealed = false;
      if (i >= items.length) {
        onKey = null;
        const kept = items.length - knew;
        body().innerHTML = `<div class="kv-quiz-empty"><strong>Knew ${knew} of ${items.length}.</strong><br><br>
          ${kept ? `${kept} stay${kept === 1 ? 's' : ''} on the list — and jump${kept === 1 ? 's' : ''} the queue if still in your catch-up backlog.` : 'List cleared.'}</div>
          <div class="kv-quiz-btns"><button class="btn" onclick="KanjiCard.close()">Close</button></div>`;
        return;
      }
      const it = items[i];
      body().innerHTML = `<div class="kv-quiz-count">${i + 1} / ${items.length} · looked up ${it.times === 1 ? 'once' : it.times + '×'}</div>
        <div class="kv-chars"><div class="kv-big">${escH(it.character)}</div></div>
        <div class="kv-meta">What’s the keyword?</div>
        <div class="kv-quiz-btns"><button class="btn" data-a="reveal">Show <span class="kv-key">space</span></button></div>`;
    };
    const reveal = async () => {
      if (revealed || busy || i >= items.length) return;
      busy = true;
      const it = items[i];
      const at = i;
      body().innerHTML = '<div class="kv-meta">loading…</div>';
      const d = await fetchKanji(it.character);
      busy = false;
      if (modal !== mine || at !== i) return;
      revealed = true;
      body().innerHTML = `<div class="kv-quiz-count">${i + 1} / ${items.length}</div>
        ${d ? html(d) : `<div class="kv-keyword">${escH(it.keyword || '')}</div>`}
        ${it.words.length ? `<div class="kv-section">Met in</div><div class="kv-quiz-words">${it.words.map(escH).join(' · ')}</div>` : ''}
        <div class="kv-quiz-btns">
          <button class="btn" data-a="miss">Not yet <span class="kv-key">F</span></button>
          <button class="btn active" data-a="knew">Knew it <span class="kv-key">space</span></button>
        </div>`;
    };
    const answer = ok => {
      if (!revealed) return;
      const it = items[i];
      if (ok) {
        knew++;
        delete cache[it.character];
        fetch('/api/kanji/lookups/clear', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({character: it.character}),
        }).catch(() => {});
      }
      i++;
      show();
    };
    modal.addEventListener('click', e => {
      const a = e.target.closest('[data-a]');
      if (!a) return;
      ({reveal, knew: () => answer(true), miss: () => answer(false)})[a.dataset.a]();
    });
    onKey = e => {
      if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); revealed ? answer(true) : reveal(); }
      else if (e.key === 'f' || e.key === 'F') { e.preventDefault(); answer(false); }
    };
    show();
  }

  // Tag markup used by review.html and vocab.html. k = {character, rtk_index, keyword, known}.
  function tag(k) {
    const inRtk = !!k.rtk_index;
    const el = inRtk ? 'button' : 'span';
    return `<${el} class="kanji-tag${k.known === false ? ' locked' : ''}${inRtk ? ' tappable' : ''}"` +
      (inRtk ? ` onclick="event.stopPropagation();KanjiCard.open('${k.character}')" title="Open the card for ${k.character}"` : '') +
      `><span class="kanji-char">${k.character}</span>` +
      `<span class="kanji-meta">${inRtk ? '#' + k.rtk_index : 'not in RTK'} ${escH(k.keyword || '')}</span></${el}>`;
  }

  const style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);

  window.KanjiCard = { fetch: fetchKanji, html, pull, open, close, tag, logLookup, lookups, quiz,
                       isOpen: () => !!modal };
})();
