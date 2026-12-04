(async function () {
  const TZ = 'Asia/Dubai';
  const POLL_MS = 5000;
  const api = TF.api;

  const grid = document.getElementById('grid');
  const state = document.getElementById('state');
  const live = document.getElementById('live');
  const liveTxt = document.getElementById('liveTxt');

  let s = await TF.getSettings();

  // ── لینک‌ها ──────────────────────────────────────────────
  const openTab = url => { api.tabs.create({ url }); window.close(); };
  document.getElementById('openOpts').onclick = e => { e.preventDefault(); api.runtime.openOptionsPage(); window.close(); };
  document.getElementById('openWeb').onclick = e => {
    e.preventDefault();
    if (s.base && s.token) openTab(s.base + '/board/' + encodeURIComponent(s.token));
  };
  const tgLink = document.getElementById('openTg');
  if (s.miniapp) {
    tgLink.hidden = false;
    tgLink.onclick = e => { e.preventDefault(); openTab(s.miniapp); };
  }

  // ── قالب‌بندی ────────────────────────────────────────────
  function parseUtc(str) {
    if (!str) return null;
    const d = new Date(str.replace(' ', 'T') + 'Z');
    return isNaN(d) ? null : d;
  }
  const timeFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, hour: '2-digit', minute: '2-digit', hour12: false });
  const dayKey = new Intl.DateTimeFormat('en-CA', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit' });
  const shortDate = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short' });
  function ago(d) {
    const sec = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (sec < 60) return 'لحظاتی پیش';
    if (sec < 3600) return Math.floor(sec / 60).toLocaleString('fa-IR') + ' دقیقه پیش';
    if (sec < 86400) return Math.floor(sec / 3600).toLocaleString('fa-IR') + ' ساعت پیش';
    return Math.floor(sec / 86400).toLocaleString('fa-IR') + ' روز پیش';
  }
  function updateDateLine() {
    const now = new Date();
    const wd = new Intl.DateTimeFormat('fa-IR', { timeZone: TZ, weekday: 'long' }).format(now);
    const fa = new Intl.DateTimeFormat('fa-IR-u-ca-persian', { timeZone: TZ, day: 'numeric', month: 'long', year: 'numeric' }).format(now);
    const en = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short', year: 'numeric' }).format(now);
    const line = document.getElementById('dateLine');
    line.textContent = wd + ' ' + fa + ' · ';
    const b = document.createElement('bdi'); b.dir = 'ltr'; b.textContent = en;
    line.append(b);
  }

  // ── کارت‌ها ──────────────────────────────────────────────
  const cards = new Map();
  let pinnedKey = '';

  function buildCard(key) {
    const el = document.createElement('div');
    el.className = 'card';
    el.title = 'نمایش این نرخ روی آیکن';
    el.innerHTML =
      '<span class="pin">📌</span>' +
      '<div class="name"></div>' +
      '<div class="vals">' +
        '<div class="top"><div class="prev"></div><div class="chg"></div></div>' +
        '<div class="value"></div>' +
        '<div class="time"><span class="ago"></span><span class="hm"></span></div>' +
      '</div>';
    el.addEventListener('click', async () => {
      pinnedKey = key;
      markPinned();
      await api.storage.local.set({ badgeKey: key });
    });
    return el;
  }
  function markPinned() {
    for (const [k, c] of cards) c.el.classList.toggle('pinned', k === pinnedKey);
  }

  function fitValue(el) {
    if (!el.isConnected) { requestAnimationFrame(() => fitValue(el)); return; }
    let size = 26;
    el.style.fontSize = size + 'px';
    const max = el.parentElement.clientWidth;
    while (size > 12 && el.scrollWidth > max) { size -= 1; el.style.fontSize = size + 'px'; }
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => document.querySelectorAll('.value').forEach(fitValue));

  function fillCard(el, it) {
    const ch = it.change || { dir: 'new' };
    el.classList.remove('up', 'down', 'flat', 'new');
    el.classList.add(ch.dir || 'new');
    el.querySelector('.name').textContent = TF.itemName(it);
    el.querySelector('.prev').textContent = it.previous_value !== null && it.previous_value !== undefined ? TF.fmt(it.previous_value) : '';
    const vEl = el.querySelector('.value');
    const vTxt = TF.fmt(it.last_value);
    if (vEl.textContent !== vTxt) { vEl.textContent = vTxt; fitValue(vEl); }
    let chg = '';
    if (ch.dir === 'up' || ch.dir === 'down') chg = (ch.dir === 'up' ? '▲' : '▼') + (ch.pct ? ' ' + Math.abs(ch.pct).toFixed(2) + '%' : '');
    el.querySelector('.chg').textContent = chg;
    const d = parseUtc(it.last_time);
    if (d) {
      const sameDay = dayKey.format(d) === dayKey.format(new Date());
      el.querySelector('.hm').textContent = (sameDay ? '' : shortDate.format(d) + ' ') + timeFmt.format(d);
      el.querySelector('.ago').textContent = ago(d);
    } else {
      el.querySelector('.hm').textContent = '';
      el.querySelector('.ago').textContent = 'بدون داده';
    }
  }

  function render(data) {
    document.getElementById('title').textContent = data.title || 'تابلو نرخ';
    const items = data.items || [];
    if (!items.length) {
      grid.innerHTML = ''; cards.clear();
      showState('هنوز نرخی برای نمایش وجود ندارد.');
      return;
    }
    state.style.display = 'none';
    const badgeItem = TF.pickBadgeItem(items, s.badgeKey);
    pinnedKey = badgeItem ? TF.itemKey(badgeItem) : '';
    const seen = new Set();
    items.forEach((it, idx) => {
      const key = TF.itemKey(it);
      seen.add(key);
      let c = cards.get(key);
      const isNew = !c;
      if (isNew) { c = { el: buildCard(key), lastTime: null }; cards.set(key, c); }
      const changed = !isNew && c.lastTime !== it.last_time;
      fillCard(c.el, it);
      if (changed) {
        c.el.classList.remove('flash-up', 'flash-down');
        void c.el.offsetWidth;
        c.el.classList.add((it.change && it.change.dir) === 'down' ? 'flash-down' : 'flash-up');
      }
      c.lastTime = it.last_time;
      if (grid.children[idx] !== c.el) grid.insertBefore(c.el, grid.children[idx] || null);
    });
    for (const [key, c] of cards) if (!seen.has(key)) { c.el.remove(); cards.delete(key); }
    markPinned();
  }

  function showState(text, withOptsLink) {
    state.style.display = '';
    state.textContent = text;
    if (withOptsLink) {
      state.append(document.createElement('br'));
      const a = document.createElement('a');
      a.href = '#'; a.textContent = 'رفتن به تنظیمات';
      a.onclick = e => { e.preventDefault(); api.runtime.openOptionsPage(); window.close(); };
      state.append(a);
    }
  }

  // ── به‌روزرسانی ──────────────────────────────────────────
  let timer = null, busy = false;
  async function poll() {
    if (busy) return;
    busy = true;
    try {
      const data = await TF.fetchBoard(s);
      if (data.ok) {
        render(data);
        live.classList.remove('off'); liveTxt.textContent = 'زنده';
      }
    } catch (e) {
      live.classList.add('off');
      if (e.code === 404) {
        clearInterval(timer); timer = null;
        grid.innerHTML = ''; cards.clear();
        liveTxt.textContent = 'قطع';
        showState('لینک تابلو نامعتبر یا منقضی شده است.', true);
      } else {
        liveTxt.textContent = 'تلاش مجدد…';
      }
    } finally {
      busy = false;
    }
  }

  updateDateLine();
  setInterval(updateDateLine, 60000);

  if (!s.token || !s.base) {
    live.classList.add('off'); liveTxt.textContent = 'قطع';
    showState('لینک تابلو هنوز وارد نشده است.', true);
    return;
  }

  // نمایش فوری آخرین داده‌ی ذخیره‌شده، سپس به‌روزرسانی زنده
  try {
    const cached = await api.storage.local.get(['lastBoard']);
    if (cached.lastBoard && cached.lastBoard.ok) render(cached.lastBoard);
  } catch (e) {}
  poll();
  timer = setInterval(poll, POLL_MS);
  api.storage.onChanged.addListener(ch => { if (ch.badgeKey) s.badgeKey = ch.badgeKey.newValue || ''; });
})();
