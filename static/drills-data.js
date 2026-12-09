// Drill content — the bulk vocabulary scene scripts can't carry naturally:
// numbers, prices, counters, telling time, dates, colours.
//
// Irregular readings are written out in full tables rather than derived from
// sound-change rules, so a rule bug can never teach a wrong reading. The only
// derived readings are plain numbers, built from hand-written hundreds and
// thousands tables (さんびゃく / ろっぴゃく / はっぴゃく / さんぜん / はっせん).
//
// Every item: { id, kana, accept[], big (prompt html), chip (compact html),
//               note?, label? (button text if not kana), check?(input, extra) }
// `accept` lists every correct reading, so a valid alternative (しちにん beside
// ななにん) is never offered as a wrong answer.
(function () {
  const rand = (a, b) => a + Math.floor(Math.random() * (b - a + 1));
  const pick = arr => arr[Math.floor(Math.random() * arr.length)];
  const fmt = n => n.toLocaleString('en-US');
  const pad = n => String(n).padStart(2, '0');

  // Kanji are shown only when every one of them is already known — the same rule
  // the passages follow. Before the known set loads, the fallback is used.
  let KNOWN = null;
  function kj(s, fallback = '') {
    if (!KNOWN) return fallback;
    return [...s].every(c => !/[一-鿿]/.test(c) || KNOWN.has(c)) ? s : fallback;
  }

  const DIG = ['', 'いち', 'に', 'さん', 'よん', 'ご', 'ろく', 'なな', 'はち', 'きゅう', 'じゅう'];

  // ── Numbers ──────────────────────────────────────────────────────────────
  const HUND = ['', 'ひゃく', 'にひゃく', 'さんびゃく', 'よんひゃく', 'ごひゃく',
                'ろっぴゃく', 'ななひゃく', 'はっぴゃく', 'きゅうひゃく'];
  const THOU = ['', 'せん', 'にせん', 'さんぜん', 'よんせん', 'ごせん',
                'ろくせん', 'ななせん', 'はっせん', 'きゅうせん'];

  // naive = the reading WITHOUT the sound changes (さんひゃく) — used only as a trap.
  function below10k(n, naive) {
    const th = Math.floor(n / 1000), h = Math.floor(n / 100) % 10,
          t = Math.floor(n / 10) % 10, o = n % 10;
    const T = naive ? (th ? (th === 1 ? '' : DIG[th]) + 'せん' : '') : THOU[th];
    const H = naive ? (h ? (h === 1 ? '' : DIG[h]) + 'ひゃく' : '') : HUND[h];
    return T + H + (t ? (t === 1 ? '' : DIG[t]) + 'じゅう' : '') + (o ? DIG[o] : '');
  }
  function numberKana(n, naive = false) {
    if (n === 0) return 'ゼロ';
    const man = Math.floor(n / 10000), rest = n % 10000;
    return (man ? below10k(man, naive) + 'まん' : '') + below10k(rest, naive);
  }
  function yenKana(n, naive = false) {
    let r = numberKana(n, naive);
    if (n % 10 === 4 && !naive) r = r.slice(0, -1);   // 4円 is よえん, not よんえん
    return r + 'えん';
  }

  // 34800 → 三万四千八百. 1 is dropped before 十/百/千 (十, 百, 千) but kept on 万 (一万).
  const KDIG = ['', '一', '二', '三', '四', '五', '六', '七', '八', '九'];
  function kanjiBelow10k(n) {
    const th = Math.floor(n / 1000), h = Math.floor(n / 100) % 10,
          t = Math.floor(n / 10) % 10, o = n % 10;
    const unit = (d, u) => d ? (d === 1 ? '' : KDIG[d]) + u : '';
    return unit(th, '千') + unit(h, '百') + unit(t, '十') + KDIG[o];
  }
  function kanjiNumeral(n) {
    const man = Math.floor(n / 10000), rest = n % 10000;
    return (man ? kanjiBelow10k(man) + '万' : '') + kanjiBelow10k(rest);
  }

  // Break a long reading at each unit so it can be scanned:
  // さんまんよんせんはっぴゃく → さんまん・よんせん・はっぴゃく. Display only — the audio,
  // the answer check and the traps all use the unbroken reading. Works on the wrong
  // options too (さんひゃく), since it splits on the unit morphemes, not the value.
  function chunk(kana) {
    return kana.replace(/(まん|せん|ぜん|ひゃく|びゃく|ぴゃく|じゅう)(?=[^・]*[ぁ-ん])(?!えん$)/g, '$1・');
  }

  function numberItem(n, yen) {
    const kana = yen ? yenKana(n) : numberKana(n);
    const txt = yen ? `${fmt(n)}<small>${kj('円', ' yen')}</small>` : fmt(n);
    return {
      id: (yen ? 'y' : 'n') + n, kana, accept: [kana], value: n,
      big: `<div class="big-num">${txt}</div>`,
      // For the "Read the kanji" mode (an opt-in mode, so the numerals always show;
      // 円 follows the known-kanji rule) and for the revealed answer.
      kanji: kanjiNumeral(n) + (yen ? kj('円', 'えん') : ''),
      kanjiShown: kj(kanjiNumeral(n)) ? kanjiNumeral(n) + (yen ? kj('円', 'えん') : '') : '',
      chip: yen ? `¥${fmt(n)}` : fmt(n),
      answer: yen ? `¥${fmt(n)}` : fmt(n),
      note: yen && n % 10 === 4 ? '4円 is read よえん' : '',
      check: input => +String(input).replace(/\D/g, '') === n,
    };
  }

  function similarNumbers(n, lo, hi) {
    const s = String(n), out = new Set();
    for (let i = 0; i < 60 && out.size < 8; i++) {
      let c;
      const r = Math.random();
      if (r < 0.45 && s.length > 1) {
        const at = rand(0, s.length - 1);
        c = +(s.slice(0, at) + rand(at === 0 ? 1 : 0, 9) + s.slice(at + 1));
      } else if (r < 0.7 && s.length > 1) {
        const at = rand(0, s.length - 2), a = s.split('');
        [a[at], a[at + 1]] = [a[at + 1], a[at]];
        c = +a.join('');
      } else {
        c = rand(lo, hi);
      }
      if (c !== n && c >= lo && c <= hi) out.add(c);
    }
    return [...out];
  }

  const NUMBER_RANGES = {
    '1-10': [1, 10], '11-99': [11, 99], '100-999': [100, 999],
    '1000-9999': [1000, 9999], '10000-99999': [10000, 99999],
  };
  function genNumber(subset) {
    const key = subset === 'mixed' ? pick(Object.keys(NUMBER_RANGES)) : subset;
    const [lo, hi] = NUMBER_RANGES[key];
    let n = rand(lo, hi);
    // Lean on the irregular hundreds/thousands — they're the whole difficulty.
    if (lo >= 100 && Math.random() < 0.45) {
      const s = String(n).split('');
      const i = s.length - 3;                       // hundreds digit
      s[i] = pick(['3', '6', '8']);
      if (s.length >= 4 && Math.random() < 0.5) s[i - 1] = pick(['3', '8']);
      if (s[0] === '0') s[0] = '3';
      n = +s.join('');
    }
    return numberItem(n, false);
  }

  const numbers = {
    id: 'numbers', name: 'Numbers', icon: '🔢', display: chunk,
    blurb: '1 to 99,999: the sound changes in さんびゃく, ろっぴゃく, はっせん, and grouping by 万.',
    subsets: [
      { id: '1-10', label: '1–10' }, { id: '11-99', label: '11–99' },
      { id: '100-999', label: '100–999', default: true }, { id: '1000-9999', label: '1,000–9,999' },
      { id: '10000-99999', label: '10,000+' }, { id: 'mixed', label: 'Mixed' },
    ],
    modes: [
      { id: 'hear-type', kind: 'type', title: 'Listen & type', desc: 'Hear a number, type the digits.' },
      { id: 'see', kind: 'see', title: 'Read it', desc: 'See digits, pick the right reading.' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear a number, pick it from four.' },
      { id: 'kanji', kind: 'kanji', title: 'Read the kanji', desc: 'See 三千八百, pick the number.' },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair digits with readings.' },
    ],
    gen: o => genNumber(o.subset),
    similar(item, o) {
      const key = o.subset === 'mixed' ? null : NUMBER_RANGES[o.subset];
      const [lo, hi] = key || [1, 99999];
      return similarNumbers(item.value, lo, hi).map(n => numberItem(n, false));
    },
    traps: item => [numberKana(item.value, true)],
    learn() {
      const tile = (n, top) => ({ top: top ?? `${fmt(n)} · ${kj(kanjiNumeral(n), '')}`, kana: numberKana(n),
                                  odd: numberKana(n) !== numberKana(n, true) });
      return [
        { title: '1 – 10', note: '4 and 7 also have し / しち, and 9 has く, but よん / なな / きゅう are the safe defaults when counting.',
          tiles: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(n => tile(n)) },
        { title: 'Tens', tiles: [10, 20, 30, 40, 50, 60, 70, 80, 90].map(n => tile(n)) },
        { title: 'Hundreds', note: 'Highlighted = sound change. 300 / 600 / 800 are the ones to drill.',
          tiles: [100, 200, 300, 400, 500, 600, 700, 800, 900].map(n => tile(n)) },
        { title: 'Thousands', note: '3,000 さんぜん and 8,000 はっせん.',
          tiles: [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000].map(n => tile(n)) },
        { title: '万 — ten thousand', note: 'Japanese groups by four digits: 34,800 = 3万4800 = さんまんよんせんはっぴゃく.',
          tiles: [10000, 20000, 30000, 50000, 34800, 86000].map(n => tile(n)) },
      ];
    },
  };

  // ── Prices ───────────────────────────────────────────────────────────────
  const KONBINI = [98, 100, 108, 110, 120, 130, 138, 140, 150, 160, 168, 178, 180, 198, 200,
                   210, 230, 248, 250, 268, 280, 298, 300, 320, 350, 380, 398, 420, 450, 480,
                   498, 500, 550, 580, 598, 650, 680, 698, 750, 780, 798, 850, 880, 980];
  function genPrice(subset) {
    const tier = subset === 'mixed' ? pick(['konbini', 'meal', 'shop', 'konbini', 'meal']) : subset;
    let n;
    if (tier === 'konbini') n = Math.random() < 0.8 ? pick(KONBINI) : 10 * rand(10, 99) + pick([0, 4, 8]);
    else if (tier === 'meal') n = 10 * rand(50, 400) - (Math.random() < 0.35 ? 20 : 0);
    else n = 100 * rand(10, 300) - (Math.random() < 0.3 ? 20 : 0);
    return numberItem(n, true);
  }
  const prices = {
    id: 'prices', name: 'Prices', icon: '💴', display: chunk,
    blurb: 'Yen at the register. Konbini totals, menus, shops, including よえん.',
    subsets: [
      { id: 'konbini', label: 'Konbini ¥100s' }, { id: 'meal', label: 'Meals ¥500–4,000' },
      { id: 'shop', label: 'Shopping ¥1,000+' }, { id: 'mixed', label: 'Mixed', default: true },
    ],
    modes: [
      { id: 'hear-type', kind: 'type', title: 'Register', desc: 'Hear the total, type what you owe.' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear a price, pick the price tag.' },
      { id: 'see', kind: 'see', title: 'Read the tag', desc: 'See a price, pick the reading.' },
      { id: 'kanji', kind: 'kanji', title: 'Read the kanji', desc: 'Menus and receipts: 三千八百円, pick the price.' },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair price tags with readings.' },
    ],
    gen: o => genPrice(o.subset),
    similar: item => similarNumbers(item.value, 10, 99999).map(n => numberItem(n, true)),
    traps: item => [yenKana(item.value, true)],
    learn() {
      const t = n => ({ top: `¥${fmt(n)}`, kana: yenKana(n), odd: yenKana(n) !== yenKana(n, true) });
      return [
        { title: 'Asking', tiles: [{ top: kj('いくらですか') || 'いくらですか', kana: 'いくらですか' },
                                   { top: kj('全部でいくらですか', 'ぜんぶでいくらですか'), kana: 'ぜんぶでいくらですか' }] },
        { title: 'Watch these', note: '4円 → よえん. Any price ending in 4 does it.',
          tiles: [4, 14, 104, 300, 600, 800, 3000, 8000].map(t) },
        { title: 'Typical totals', tiles: [138, 298, 480, 980, 1080, 3480, 12800].map(t) },
      ];
    },
  };

  // ── Counters ─────────────────────────────────────────────────────────────
  const COUNTERS = [
    { id: 'tsu', short: 'things', k: 'つ', base: 'つ', use: 'general things (up to 10)', objs: ['🍙', '🍑', '🧁', '🥐'],
      r: ['ひとつ', 'ふたつ', 'みっつ', 'よっつ', 'いつつ', 'むっつ', 'ななつ', 'やっつ', 'ここのつ', 'とお'],
      clash: ['ko'], q: 'いくつ',
      trapsFor: n => [{ 1: 'ひとり', 2: 'ふたり', 3: 'むっつ', 4: 'やっつ', 5: 'いつか', 6: 'みっつ',
                        7: 'なのか', 8: 'よっつ', 9: 'ここのか', 10: 'とおか' }[n]] },
    { id: 'nin', short: 'people', k: '人', base: 'にん', use: 'people', objs: ['🧍'], clash: ['mei'], q: 'なんにん',
      r: ['ひとり', 'ふたり', 'さんにん', 'よにん', 'ごにん', 'ろくにん', 'ななにん', 'はちにん', 'きゅうにん', 'じゅうにん'],
      alt: { 7: ['しちにん'] }, variants: ['にん'] },
    { id: 'mei', short: 'guests', k: '名', base: 'めい', use: 'people, formal (restaurants: 何名様ですか)', objs: ['🧍'], clash: ['nin'],
      q: 'なんめいさま', scene: '🍽️',
      r: ['いちめい', 'にめい', 'さんめい', 'よんめい', 'ごめい', 'ろくめい', 'ななめい', 'はちめい', 'きゅうめい', 'じゅうめい'],
      alt: { 7: ['しちめい'] }, variants: ['めい'] },
    { id: 'hon', short: 'long things', k: '本', base: 'ほん', use: 'long thin things: bottles, umbrellas, pens', objs: ['🍾', '☂️', '🖊️', '🍌'],
      q: 'なんぼん', hrow: true,
      r: ['いっぽん', 'にほん', 'さんぼん', 'よんほん', 'ごほん', 'ろっぽん', 'ななほん', 'はっぽん', 'きゅうほん', 'じゅっぽん'],
      alt: { 10: ['じっぽん'] }, variants: ['ほん', 'ぼん', 'ぽん'] },
    { id: 'hai', short: 'drinks', k: '杯', base: 'はい', use: 'cups, glasses, bowls', objs: ['🍺', '☕', '🍜', '🍵'], q: 'なんばい', hrow: true,
      r: ['いっぱい', 'にはい', 'さんばい', 'よんはい', 'ごはい', 'ろっぱい', 'ななはい', 'はっぱい', 'きゅうはい', 'じゅっぱい'],
      alt: { 10: ['じっぱい'] }, variants: ['はい', 'ばい', 'ぱい'] },
    { id: 'mai', short: 'flat things', k: '枚', base: 'まい', use: 'flat things: tickets, shirts, paper', objs: ['🎟️', '👕', '📄', '🍘'], q: 'なんまい',
      r: ['いちまい', 'にまい', 'さんまい', 'よんまい', 'ごまい', 'ろくまい', 'ななまい', 'はちまい', 'きゅうまい', 'じゅうまい'],
      variants: ['まい'] },
    { id: 'ko', short: 'small things', k: '個', base: 'こ', use: 'small round things', objs: ['🍎', '🥚', '🧊', '🍊'], clash: ['tsu'], q: 'なんこ',
      r: ['いっこ', 'にこ', 'さんこ', 'よんこ', 'ごこ', 'ろっこ', 'ななこ', 'はっこ', 'きゅうこ', 'じゅっこ'],
      alt: { 8: ['はちこ'], 10: ['じっこ'] }, variants: ['こ', 'ご'] },
    { id: 'hiki', short: 'animals', k: '匹', base: 'ひき', use: 'small animals, fish', objs: ['🐈', '🐟', '🐕', '🐸'], q: 'なんびき', hrow: true,
      r: ['いっぴき', 'にひき', 'さんびき', 'よんひき', 'ごひき', 'ろっぴき', 'ななひき', 'はっぴき', 'きゅうひき', 'じゅっぴき'],
      alt: { 10: ['じっぴき'] }, variants: ['ひき', 'びき', 'ぴき'] },
    { id: 'satsu', short: 'books', k: '冊', base: 'さつ', use: 'books, magazines', objs: ['📕', '📘', '📗'], q: 'なんさつ',
      r: ['いっさつ', 'にさつ', 'さんさつ', 'よんさつ', 'ごさつ', 'ろくさつ', 'ななさつ', 'はっさつ', 'きゅうさつ', 'じゅっさつ'],
      alt: { 10: ['じっさつ'] }, variants: ['さつ', 'ざつ'] },
    { id: 'dai', short: 'machines', k: '台', base: 'だい', use: 'machines, cars, bikes', objs: ['🚗', '🚲', '📱', '💻'], q: 'なんだい',
      r: ['いちだい', 'にだい', 'さんだい', 'よんだい', 'ごだい', 'ろくだい', 'ななだい', 'はちだい', 'きゅうだい', 'じゅうだい'],
      variants: ['だい', 'たい'] },
    { id: 'kai', short: 'times', k: '回', base: 'かい', use: 'times, occurrences', objs: ['🔁'], q: 'なんかい', action: true,
      r: ['いっかい', 'にかい', 'さんかい', 'よんかい', 'ごかい', 'ろっかい', 'ななかい', 'はっかい', 'きゅうかい', 'じゅっかい'],
      alt: { 8: ['はちかい'], 10: ['じっかい'] }, variants: ['かい', 'がい'] },
    { id: 'gai', short: 'floors', k: '階', base: 'かい', use: 'floors of a building', objs: ['🛗'], q: 'なんがい', action: true,
      r: ['いっかい', 'にかい', 'さんがい', 'よんかい', 'ごかい', 'ろっかい', 'ななかい', 'はっかい', 'きゅうかい', 'じゅっかい'],
      alt: { 3: ['さんかい'], 10: ['じっかい'] }, variants: ['かい', 'がい'] },
    { id: 'haku', short: 'nights', k: '泊', base: 'はく', use: 'nights of a stay', objs: ['🌙'], q: 'なんぱく', action: true, hrow: true,
      r: ['いっぱく', 'にはく', 'さんぱく', 'よんはく', 'ごはく', 'ろっぱく', 'ななはく', 'はっぱく', 'きゅうはく', 'じゅっぱく'],
      alt: { 4: ['よんぱく'], 10: ['じっぱく'] }, variants: ['はく', 'ばく', 'ぱく'] },
  ];
  const COUNTER_BY_ID = Object.fromEntries(COUNTERS.map(c => [c.id, c]));
  const STEMS = { 1: ['いち', 'いっ'], 6: ['ろく', 'ろっ'], 8: ['はち', 'はっ'], 10: ['じゅう', 'じゅっ'] };

  function counterVisual(c, n, obj, small) {
    if (c.id === 'gai') return small ? `🛗${n}F` : `<div class="scene">🛗</div><div class="big-num">${n}F</div>`;
    if (c.id === 'kai') return small ? `🔁×${n}` : `<div class="scene">🔁</div><div class="big-num">×${n}<small> times</small></div>`;
    if (c.id === 'haku') return small ? `🏨🌙×${n}` : `<div class="scene">🏨</div><div class="emoji-row">${'🌙'.repeat(n)}</div><div class="caption">nights</div>`;
    if (small) return `${c.scene || ''}${obj}×${n}`;
    return (c.scene ? `<div class="scene">${c.scene}</div>` : '') +
           `<div class="emoji-row">${obj.repeat(n)}</div>` +
           (c.scene ? `<div class="caption">at a restaurant</div>` : '');
  }

  function counterItem(c, n, obj) {
    obj = obj || pick(c.objs);
    const kana = c.r[n - 1];
    return {
      id: `${c.id}${n}`, kana, accept: [kana, ...((c.alt || {})[n] || [])], counter: c, n, obj,
      big: counterVisual(c, n, obj), chip: counterVisual(c, n, obj, true),
      note: `${n}${kj(c.k, '')}: ${c.use}`,
    };
  }

  function enabledCounters(o) {
    const on = (o.counters && o.counters.length) ? o.counters : COUNTERS.map(c => c.id);
    return COUNTERS.filter(c => on.includes(c.id));
  }
  // "Which counter?" only asks about counters tied to an object. つ fits nearly
  // anything and 名 is 人 in a formal register, so neither has one right answer.
  const isObjectCounter = c => !c.action && c.id !== 'tsu' && c.id !== 'mei';
  function maxCount(o) { return o.subset === '1-5' ? 5 : 10; }

  const counters = {
    id: 'counters', name: 'Counters', icon: '🍺',
    blurb: 'ひとつ, ふたり, いっぽん, さんばい, さんがい. Counting people, drinks, tickets, floors and nights.',
    subsets: [{ id: '1-5', label: '1–5' }, { id: '1-10', label: '1–10', default: true }],
    picker: { key: 'counters', label: 'Counters',
              options: () => COUNTERS.map(c => ({ id: c.id, label: `${kj(c.k, '')} ${c.id === 'tsu' ? '〜つ' : c.base} · ${c.short}` })) },
    modes: [
      { id: 'see', kind: 'see', title: 'Count it', desc: 'See 🍺🍺🍺, pick さんばい.' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear いっぽん, pick the picture.' },
      { id: 'which', kind: 'see', title: 'Which counter?', desc: 'See an object, pick its counter.',
        gen(o) {
          const pool = enabledCounters(o).filter(isObjectCounter);
          const c = pick(pool.length >= 2 ? pool : COUNTERS.filter(isObjectCounter));
          return this.item(c);
        },
        item(c, obj) {
          obj = obj || pick(c.objs);
          const n = rand(1, 5);
          return { id: 'w' + c.id, kana: c.base, accept: [c.base], counter: c, say: c.r[n - 1],
                   label: `${kj(c.k, '')} <span class="kana">${c.base}</span>`,
                   big: `<div class="scene huge">${obj}</div>`, chip: obj,
                   note: `${kj(c.k, c.base)}: ${c.use} (e.g. ${c.r[n - 1]})` };
        },
        similar(item) {
          return COUNTERS.filter(c => isObjectCounter(c) && c.id !== item.counter.id).map(c => this.item(c));
        },
        traps: () => [],
      },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair pictures with counts.' },
    ],
    gen(o) {
      const c = pick(enabledCounters(o));
      return counterItem(c, rand(1, maxCount(o)));
    },
    similar(item, o) {
      const c = item.counter, n = item.n, out = [], max = maxCount(o);
      for (const d of [-1, 1, -2, 2]) if (n + d >= 1 && n + d <= max) out.push(counterItem(c, n + d, item.obj));
      for (const other of COUNTERS) {
        if (other.id === c.id || (c.clash || []).includes(other.id)) continue;
        out.push(counterItem(other, n));
      }
      return out;
    },
    traps(item) {
      const c = item.counter, n = item.n;
      if (c.trapsFor) return c.trapsFor(n);
      const stems = STEMS[n] || [DIG[n]];
      const out = [];
      for (const s of stems) for (const v of c.variants) out.push(s + v);
      if (c.id === 'nin' && n <= 2) out.push(n === 1 ? 'いちにん' : 'ににん');
      if (c.id === 'nin' && n === 4) out.push('よんにん');
      return out;
    },
    learn() {
      return COUNTERS.map(c => ({
        title: `${kj(c.k, '')} ${c.base === 'つ' ? '〜つ' : c.base}: ${c.use}`,
        note: `How many? ${c.q}`,
        tiles: c.r.map((kana, i) => {
          const n = i + 1, plain = n === 10 && c.id === 'tsu' ? 'じゅう' : DIG[n] + c.base;
          return { top: counterVisual(c, n, c.objs[0], true), kana, odd: kana !== plain,
                   alt: ((c.alt || {})[n] || []).join(' / ') };
        }).concat([{ top: '?', kana: c.q }]),
      }));
    },
  };

  // ── Time ─────────────────────────────────────────────────────────────────
  const HOURS = ['', 'いちじ', 'にじ', 'さんじ', 'よじ', 'ごじ', 'ろくじ', 'しちじ',
                 'はちじ', 'くじ', 'じゅうじ', 'じゅういちじ', 'じゅうにじ'];
  const MIN1 = ['', 'いっぷん', 'にふん', 'さんぷん', 'よんぷん', 'ごふん',
                'ろっぷん', 'ななふん', 'はっぷん', 'きゅうふん'];
  // Wrong ぷん/ふん choices only. Where both are genuinely heard (さんふん,
  // よんふん, はちふん) there is no trap.
  const MIN_TRAP = ['', 'いちふん', 'にぷん', '', '', 'ごぷん', 'ろくふん', 'ななぷん', '', 'きゅうぷん'];

  function minuteKana(m) {
    const t = Math.floor(m / 10), o = m % 10;
    const tens = t > 1 ? DIG[t] : '';
    return o === 0 ? tens + 'じゅっぷん' : (t ? tens + 'じゅう' : '') + MIN1[o];
  }
  function minuteAlts(m) {
    const k = minuteKana(m), out = [];
    if (m % 10 === 0) out.push(k.replace(/じゅっぷん$/, 'じっぷん'));
    if (m % 10 === 7) out.push(k.replace(/ななふん$/, 'しちふん'));
    if (m % 10 === 8) out.push(k.replace(/はっぷん$/, 'はちふん'));
    if (m === 30) out.push('さんじゅっぷん', 'さんじっぷん');
    return out;
  }

  function clockSVG(h, m) {
    const rad = d => d * Math.PI / 180, f = x => x.toFixed(1);
    const ha = rad(((h % 12) + m / 60) * 30), ma = rad(m * 6);
    const ticks = Array.from({ length: 12 }, (_, i) => {
      const a = rad(i * 30), r1 = i % 3 === 0 ? 37 : 41;
      return `<line x1="${f(50 + r1 * Math.sin(a))}" y1="${f(50 - r1 * Math.cos(a))}" x2="${f(50 + 45 * Math.sin(a))}" y2="${f(50 - 45 * Math.cos(a))}" stroke-width="${i % 3 === 0 ? 3 : 1.5}"/>`;
    }).join('');
    return `<svg class="clock" viewBox="0 0 100 100" aria-label="${h}:${pad(m)}">` +
      `<circle cx="50" cy="50" r="47" fill="none" stroke-width="2.5"/>${ticks}` +
      `<text x="50" y="27" text-anchor="middle" font-size="10" stroke="none">12</text>` +
      `<line x1="50" y1="50" x2="${f(50 + 24 * Math.sin(ha))}" y2="${f(50 - 24 * Math.cos(ha))}" stroke-width="5.5" stroke-linecap="round"/>` +
      `<line class="min-hand" x1="50" y1="50" x2="${f(50 + 37 * Math.sin(ma))}" y2="${f(50 - 37 * Math.cos(ma))}" stroke-width="3" stroke-linecap="round"/>` +
      `<circle cx="50" cy="50" r="3.5" stroke="none"/></svg>`;
  }

  function timeItem(h, m, ampm, analog) {
    const pre = ampm ? (ampm === 'am' ? 'ごぜん' : 'ごご') : '';
    const hk = HOURS[h];
    const mk = m === 0 ? '' : m === 30 ? 'はん' : minuteKana(m);
    const kana = pre + hk + mk;
    const accept = [kana, ...(m ? minuteAlts(m) : []).map(a => pre + hk + a)];
    const ampmLabel = ampm ? kj(ampm === 'am' ? '午前' : '午後', ampm.toUpperCase()) + ' ' : '';
    const digital = `${ampmLabel}${h}:${pad(m)}`;
    return {
      id: `t${ampm || ''}${h}:${m}`, kana, accept, h, m, ampm,
      big: analog ? clockSVG(h, m) : `<div class="big-num digital">${digital}</div>`,
      chip: analog ? `<span class="mini-clock">${clockSVG(h, m)}</span>` : digital,
      answer: digital,
      note: m === 30 ? 'はん = half past (さんじゅっぷん is also fine)' : '',
      check(input, ap) {
        const d = String(input).replace(/\D/g, '');
        if (!d) return false;
        const hh = d.length <= 2 ? +d : +d.slice(0, -2), mm = d.length <= 2 ? 0 : +d.slice(-2);
        return hh === h && mm === m && (!ampm || ap === ampm);
      },
    };
  }

  function genMinute(subset) {
    if (subset === 'hours') return 0;
    if (subset === 'half') return pick([0, 30, 30]);
    if (subset === 'five') return 5 * rand(0, 11);
    return rand(0, 59);
  }
  const HOUR_CONFUSE = { 1: [7], 7: [1, 4], 4: [7, 9], 9: [4, 1], 8: [1], 6: [9] };
  const MIN_CONFUSE = m => {
    const t = Math.floor(m / 10), o = m % 10, out = [];
    if (o && t) out.push(o * 10 + t);           // 15 ↔ 51, じゅうご vs ごじゅう
    out.push(m + 5, m - 5, m + 10, m - 10, m + 1, m - 1);
    return out;
  };

  const time = {
    id: 'time', name: 'Time', icon: '🕓',
    blurb: 'よじ, しちじ, くじ, いっぷん / にふん / さんぷん, はん, ごぜん / ごご. Trains, check-in and reservations.',
    subsets: [
      { id: 'hours', label: 'o\'clock' }, { id: 'half', label: '+ はん' },
      { id: 'five', label: '5-minute', default: true }, { id: 'any', label: 'Any minute' },
    ],
    toggles: [{ key: 'ampm', label: 'ごぜん / ごご' }],
    modes: [
      { id: 'see', kind: 'see', title: 'Read the clock', desc: 'See a clock, pick the reading.' },
      { id: 'hear-type', kind: 'type', title: 'Listen & type', desc: 'Hear a time, type it (425 = 4:25).' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear a time, pick the clock.' },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair clocks with readings.' },
    ],
    gen(o) {
      const h = rand(1, 12), m = genMinute(o.subset);
      const ampm = o.ampm ? pick(['am', 'pm']) : null;
      const analog = !ampm && o.subset !== 'any' && Math.random() < 0.65;
      return timeItem(h, m, ampm, analog);
    },
    similar(item, o) {
      const analog = item.big.includes('<svg'), out = [];
      const okMin = m => m >= 0 && m < 60 && (o.subset === 'any' || (o.subset === 'five' ? m % 5 === 0 :
                         o.subset === 'half' ? (m === 0 || m === 30) : m === 0));
      for (const h2 of HOUR_CONFUSE[item.h] || []) out.push(timeItem(h2, item.m, item.ampm, analog));
      for (const h2 of [item.h % 12 + 1, (item.h + 10) % 12 + 1]) out.push(timeItem(h2, item.m, item.ampm, analog));
      for (const m2 of MIN_CONFUSE(item.m)) if (okMin(m2)) out.push(timeItem(item.h, m2, item.ampm, analog));
      if (o.subset === 'half') out.push(timeItem(item.h, item.m ? 0 : 30, item.ampm, analog));
      if (item.ampm) out.push(timeItem(item.h, item.m, item.ampm === 'am' ? 'pm' : 'am', analog));
      return out;
    },
    traps(item) {
      const pre = item.ampm ? (item.ampm === 'am' ? 'ごぜん' : 'ごご') : '';
      const out = [];
      if (item.h === 4) out.push(pre + 'よんじ' + (item.kana.slice(pre.length + 2)));
      if (item.h === 9) out.push(pre + 'きゅうじ' + (item.kana.slice(pre.length + 2)));
      const o = item.m % 10, t = Math.floor(item.m / 10);
      if (item.m && item.m !== 30 && MIN_TRAP[o]) {
        out.push(pre + HOURS[item.h] + (t ? (t > 1 ? DIG[t] : '') + 'じゅう' : '') + MIN_TRAP[o]);
      }
      if (item.m && o === 0 && item.m !== 30) out.push(pre + HOURS[item.h] + (t > 1 ? DIG[t] : '') + 'じゅうふん');
      return out;
    },
    learn() {
      return [
        { title: 'Hours', note: 'Highlighted: 4 よじ, 7 しちじ, 9 くじ. No よん, なな or きゅう here.',
          tiles: HOURS.slice(1).map((k, i) => ({ top: `${i + 1}:00`, kana: k, odd: [4, 7, 9].includes(i + 1) })) },
        { title: 'Minutes', note: 'ぷん after 1, 3, 4, 6, 8, 10; ふん after 2, 5, 7, 9.',
          tiles: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(m => ({ top: `:${pad(m)}`, kana: minuteKana(m),
                   odd: MIN1[m] ? MIN1[m].endsWith('ぷん') : true, alt: minuteAlts(m).join(' / ') })) },
        { title: 'Useful', tiles: [
          { top: ':15', kana: 'じゅうごふん' }, { top: ':30', kana: 'はん' }, { top: ':45', kana: 'よんじゅうごふん' },
          { top: 'AM', kana: 'ごぜん' }, { top: 'PM', kana: 'ごご' }, { top: '?', kana: 'なんじですか' },
          { top: '? min', kana: 'なんぷん' }, { top: 'exactly', kana: 'ちょうど' }, { top: '〜まえ', kana: 'ごふんまえ' },
        ] },
      ];
    },
  };

  // ── Dates ────────────────────────────────────────────────────────────────
  const MONTHS = ['', 'いちがつ', 'にがつ', 'さんがつ', 'しがつ', 'ごがつ', 'ろくがつ', 'しちがつ',
                  'はちがつ', 'くがつ', 'じゅうがつ', 'じゅういちがつ', 'じゅうにがつ'];
  const MONTH_EN = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const MONTH_TRAP = { 4: 'よんがつ', 7: 'なながつ', 9: 'きゅうがつ' };
  const DAYS = ['', 'ついたち', 'ふつか', 'みっか', 'よっか', 'いつか', 'むいか', 'なのか', 'ようか', 'ここのか', 'とおか',
    'じゅういちにち', 'じゅうににち', 'じゅうさんにち', 'じゅうよっか', 'じゅうごにち', 'じゅうろくにち', 'じゅうしちにち',
    'じゅうはちにち', 'じゅうくにち', 'はつか', 'にじゅういちにち', 'にじゅうににち', 'にじゅうさんにち', 'にじゅうよっか',
    'にじゅうごにち', 'にじゅうろくにち', 'にじゅうしちにち', 'にじゅうはちにち', 'にじゅうくにち', 'さんじゅうにち',
    'さんじゅういちにち'];
  const DAY_TRAP = { 1: ['いちにち'], 2: ['ににち'], 3: ['さんにち', 'むいか'], 4: ['よんにち', 'ようか'], 5: ['ごにち'],
    6: ['ろくにち', 'みっか'], 7: ['ななにち'], 8: ['はちにち', 'よっか'], 9: ['きゅうにち', 'ここのつ'],
    10: ['じゅうにち', 'とお'], 14: ['じゅうよんにち'], 20: ['にじゅうにち', 'はちか'], 24: ['にじゅうよんにち'] };
  const WEEK = [['月', 'げつようび', 'Mon'], ['火', 'かようび', 'Tue'], ['水', 'すいようび', 'Wed'],
                ['木', 'もくようび', 'Thu'], ['金', 'きんようび', 'Fri'], ['土', 'どようび', 'Sat'], ['日', 'にちようび', 'Sun']];
  const REL = [[-2, 'おととい', 'day before yesterday'], [-1, 'きのう', 'yesterday'], [0, 'きょう', 'today'],
               [1, 'あした', 'tomorrow'], [2, 'あさって', 'day after tomorrow']];

  const monthLabel = m => kj(`${m}月`, MONTH_EN[m]);
  const calPage = (top, day) =>
    `<div class="cal"><div class="cal-top">${top}</div><div class="cal-day">${day}</div></div>`;

  function monthItem(m) {
    return { id: 'm' + m, kana: MONTHS[m], accept: [MONTHS[m]], m,
             big: `<div class="big-num">${monthLabel(m)}</div>`, chip: monthLabel(m),
             note: [4, 7, 9].includes(m) ? '4月 しがつ, 7月 しちがつ, 9月 くがつ' : '' };
  }
  function dayItem(d) {
    return { id: 'd' + d, kana: DAYS[d], accept: [DAYS[d]], d,
             big: calPage('&nbsp;', `${d}<small>${kj('日', '')}</small>`), chip: `${d}${kj('日', 'th')}`,
             note: d <= 10 || [14, 20, 24].includes(d) ? 'irregular: learn it as its own word' : '' };
  }
  function weekItem(i) {
    const [k, kana, en] = WEEK[i];
    const label = kj(k, en);
    return { id: 'w' + i, kana, accept: [kana], i,
             big: `<div class="big-num">${label}<small>${kj('曜日', '')}</small></div>`, chip: label,
             note: kj(k + '曜日', en) };
  }
  function fullDateItem(m, d) {
    return { id: `f${m}-${d}`, kana: MONTHS[m] + DAYS[d], accept: [MONTHS[m] + DAYS[d]], m, d,
             big: calPage(monthLabel(m), `${d}<small>${kj('日', '')}</small>`),
             chip: `${monthLabel(m)} ${d}${kj('日', '')}` };
  }
  function relItem(off) {
    const [, kana, en] = REL.find(r => r[0] === off);
    const strip = small => `<div class="rel${small ? ' small' : ''}">` + REL.map(([o]) =>
      `<span class="${o === 0 ? 'today' : ''} ${o === off ? 'target' : ''}">${o === 0 ? '●' : ''}</span>`).join('') + '</div>';
    return { id: 'r' + off, kana, accept: [kana], off,
             big: strip(false) + '<div class="caption">● = today</div>', chip: strip(true), note: en };
  }
  const DIM = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

  const dates = {
    id: 'dates', name: 'Dates', icon: '📅',
    blurb: 'Months, ついたち to さんじゅういちにち, days of the week, and きのう / あした / あさって.',
    subsets: [
      { id: 'months', label: 'Months' }, { id: 'days', label: 'Days 1–31', default: true },
      { id: 'week', label: 'Weekdays' }, { id: 'full', label: 'Full dates' }, { id: 'rel', label: 'きのう / あした' },
    ],
    modes: [
      { id: 'see', kind: 'see', title: 'Read it', desc: 'See the date, pick the reading.' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear it, pick the calendar.' },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair dates with readings.' },
    ],
    gen(o) {
      switch (o.subset) {
        case 'months': return monthItem(rand(1, 12));
        case 'week': return weekItem(rand(0, 6));
        case 'rel': return relItem(rand(-2, 2));
        case 'full': { const m = rand(1, 12); return fullDateItem(m, Math.random() < 0.5 ? rand(1, 10) : rand(1, DIM[m])); }
        default: return dayItem(Math.random() < 0.5 ? pick([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 14, 20, 24]) : rand(1, 31));
      }
    },
    similar(item, o) {
      switch (o.subset) {
        case 'months': return [item.m % 12 + 1, (item.m + 10) % 12 + 1, 4, 7, 9, 1].map(monthItem);
        case 'week': return WEEK.map((_, i) => weekItem(i));
        case 'rel': return REL.map(r => relItem(r[0]));
        case 'full': return [fullDateItem(item.m, Math.min(DIM[item.m], item.d + 1)), fullDateItem(item.m % 12 + 1, item.d > 28 ? 28 : item.d),
                             ...[4, 8, 3, 6, 9, 20, 14, 24].filter(d => d !== item.d).map(d => fullDateItem(item.m, d))];
        default: {
          // Irregular days get confused with each other (よっか/ようか, みっか/むいか);
          // regular ones with their neighbours (じゅうごにち / じゅうろくにち / にじゅうごにち).
          const d = item.d, irregular = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 14, 20, 24];
          const near = [d - 1, d + 1, d - 10, d + 10, +String(d).split('').reverse().join('')];
          const pool = irregular.includes(d) ? [...irregular, ...near] : near.concat(d % 10 === 4 ? [4, 14, 24] : []);
          return pool.filter(x => x >= 1 && x <= 31 && x !== d).map(dayItem);
        }
      }
    },
    traps(item, o) {
      if (o.subset === 'months') return [MONTH_TRAP[item.m]];
      if (o.subset === 'days') return DAY_TRAP[item.d] || [];
      if (o.subset === 'full') return [
        MONTH_TRAP[item.m] ? MONTH_TRAP[item.m] + DAYS[item.d] : null,
        ...(DAY_TRAP[item.d] || []).map(t => MONTHS[item.m] + t)];
      return [];
    },
    learn() {
      return [
        { title: 'Months', note: '4月 しがつ, 7月 しちがつ, 9月 くがつ.',
          tiles: MONTHS.slice(1).map((k, i) => ({ top: monthLabel(i + 1), kana: k, odd: [4, 7, 9].includes(i + 1) })) },
        { title: 'Days of the month', note: '1–10, 14, 20 and 24 are irregular. 1日 is ついたち; いちにち means "one day".',
          tiles: DAYS.slice(1).map((k, i) => ({ top: `${i + 1}`, kana: k, odd: i < 10 || [14, 20, 24].includes(i + 1) })) },
        { title: 'Days of the week', tiles: WEEK.map(([k, kana, en]) => ({ top: kj(k, en), kana })) },
        { title: 'Relative days', tiles: REL.map(([, kana, en]) => ({ top: en, kana })) },
        { title: 'Asking', tiles: [{ top: 'what date?', kana: 'なんにち' }, { top: 'what month?', kana: 'なんがつ' },
                                   { top: 'what day?', kana: 'なんようび' }] },
      ];
    },
  };

  // ── Colours ──────────────────────────────────────────────────────────────
  const COLORS = [
    { kana: 'あか', k: '赤', css: '#d23c3c', adj: 'あかい' },
    { kana: 'あお', k: '青', css: '#2f6fd6', adj: 'あおい' },
    { kana: 'しろ', k: '白', css: '#f4f4f0', adj: 'しろい' },
    { kana: 'くろ', k: '黒', css: '#0c0c0c', adj: 'くろい' },
    { kana: 'きいろ', k: '黄色', css: '#f2c81b', adj: 'きいろい' },
    { kana: 'ちゃいろ', k: '茶色', css: '#7a4a24', adj: 'ちゃいろい' },
    { kana: 'みどり', k: '緑', css: '#3a9d4a' },
    { kana: 'むらさき', k: '紫', css: '#7b4bb3' },
    { kana: 'ピンク', k: '', css: '#f29ab9' },
    { kana: 'オレンジ', k: '', css: '#f08a24' },
    { kana: 'はいいろ', k: '灰色', css: '#8a8a8a', also: 'グレー' },
    { kana: 'みずいろ', k: '水色', css: '#8fd0f0' },
    { kana: 'こん', k: '紺', css: '#1d2a5a', also: 'ネイビー' },
    { kana: 'ベージュ', k: '', css: '#d8c5a0' },
    { kana: 'きんいろ', k: '金色', css: 'linear-gradient(135deg,#f6e27a,#b8860b 55%,#f3d670)' },
    { kana: 'ぎんいろ', k: '銀色', css: 'linear-gradient(135deg,#f2f2f2,#9a9a9a 55%,#e0e0e0)' },
  ];
  const COLOR_CLASH = { 'はいいろ': ['ぎんいろ'], 'ぎんいろ': ['はいいろ', 'しろ'], 'きんいろ': ['きいろ'],
                        'きいろ': ['きんいろ'], 'こん': ['あお', 'くろ'], 'あお': ['こん'], 'くろ': ['こん'],
                        'しろ': ['ぎんいろ'], 'ベージュ': ['ちゃいろ'], 'ちゃいろ': ['ベージュ'] };
  function colorItem(c) {
    const kanji = c.k ? kj(c.k, '') : '';
    return {
      id: 'c' + c.kana, kana: c.kana, accept: [c.kana, ...(c.also ? [c.also] : [])], color: c,
      big: `<div class="swatch" style="background:${c.css}"></div>`,
      chip: `<span class="swatch mini" style="background:${c.css}"></span>`,
      note: [kanji, c.adj ? `adjective: ${c.adj}` : `before a noun: ${c.kana}の`, c.also ? `also ${c.also}` : '']
            .filter(Boolean).join(' · '),
    };
  }
  const colors = {
    id: 'colors', name: 'Colours', icon: '🎨',
    blurb: 'あか, あお, きいろ, こん, ベージュ and more. For clothes shopping and describing things.',
    subsets: [{ id: 'basic', label: 'Basic 8' }, { id: 'all', label: 'All 16', default: true }],
    modes: [
      { id: 'see', kind: 'see', title: 'Name it', desc: 'See a colour, pick its name.' },
      { id: 'hear', kind: 'hear', title: 'Listen & pick', desc: 'Hear a colour, tap the swatch.' },
      { id: 'match', kind: 'match', title: 'Match', desc: 'Pair swatches with names.' },
    ],
    gen: o => colorItem(pick(o.subset === 'basic' ? COLORS.slice(0, 8) : COLORS)),
    similar(item, o) {
      const pool = o.subset === 'basic' ? COLORS.slice(0, 8) : COLORS;
      const clash = COLOR_CLASH[item.kana] || [];
      return pool.filter(c => c.kana !== item.kana && !clash.includes(c.kana)).map(colorItem);
    },
    traps: () => [],   // あかい is as correct as あか for a swatch — no honest trap
    learn() {
      return [{ title: 'Colours', note: 'The six with an い-adjective form (あかい…) are used directly before nouns: あかいシャツ. The rest take の: みどりのシャツ.',
        tiles: COLORS.map(c => ({ top: `<span class="swatch mini" style="background:${c.css}"></span>`,
                                  kana: c.kana, alt: [c.adj, c.also].filter(Boolean).join(' / ') })) }];
    },
  };

  window.DrillData = {
    categories: [numbers, prices, counters, time, dates, colors],
    setKnown(set) { KNOWN = set; },
    COUNTER_BY_ID,
  };
})();
