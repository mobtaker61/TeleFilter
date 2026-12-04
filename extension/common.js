// مشترک بین popup، تنظیمات و service worker
(function (g) {
  const api = g.chrome || g.browser;

  async function getSettings() {
    const cfg = g.TF_CONFIG || {};
    let s = {};
    try { s = await api.storage.local.get(['token', 'base', 'badgeKey']); } catch (e) {}
    return {
      base: (s.base || cfg.base || '').replace(/\/+$/, ''),
      token: s.token || cfg.token || '',
      miniapp: cfg.miniapp || '',
      badgeKey: s.badgeKey || '',
    };
  }

  // لینک کامل تابلو یا خود توکن → {base, token}
  function parseBoardLink(text, fallbackBase) {
    text = String(text || '').trim();
    if (!text) return null;
    const m = text.match(/^(https?:\/\/[^/]+)\/board\/([A-Za-z0-9_\-]+)/);
    if (m) return { base: m[1], token: m[2] };
    const q = text.match(/startapp=([A-Za-z0-9_\-]+)/);
    if (q) return { base: fallbackBase, token: q[1] };
    if (/^[A-Za-z0-9_\-]{8,}$/.test(text)) return { base: fallbackBase, token: text };
    return null;
  }

  async function fetchBoard(s) {
    const r = await fetch(s.base + '/api/public/' + encodeURIComponent(s.token) + '/board', { cache: 'no-store' });
    if (r.status === 404) { const e = new Error('invalid'); e.code = 404; throw e; }
    return r.json();
  }

  const itemKey = it => it.group_id + ':' + it.topic_id;
  const itemName = it => it.chart_label || it.name || ('Topic ' + it.topic_id);

  // ارز پیش‌فرض روی آیکن: دلار تهران، وگرنه اولین دلار، وگرنه اولین کارت
  function pickBadgeItem(items, key) {
    if (!items || !items.length) return null;
    if (key) { const f = items.find(it => itemKey(it) === key); if (f) return f; }
    return items.find(it => /دلار\s*تهران/.test(itemName(it)))
        || items.find(it => /دلار/.test(itemName(it)))
        || items[0];
  }

  // نرخ فشرده برای badge (حداکثر ۴ کاراکتر)
  function compact(v) {
    const n = Number(v);
    if (!isFinite(n)) return '';
    const a = Math.abs(n);
    if (a < 10) return String(+n.toFixed(2));
    if (a < 10000) return String(Math.round(n));
    if (a < 1e6) return Math.round(n / 1000) + 'k';
    if (a < 1e7) return (+(n / 1e6).toFixed(1)) + 'M';
    if (a < 1e9) return Math.round(n / 1e6) + 'M';
    return Math.round(n / 1e9) + 'B';
  }

  function fmt(v) {
    if (v === null || v === undefined) return '—';
    const n = Number(v);
    if (Number.isInteger(n)) return n.toLocaleString('en-US');
    return n.toLocaleString('en-US', { maximumFractionDigits: Math.abs(n) < 10 ? 4 : 2 });
  }

  g.TF = { api, getSettings, parseBoardLink, fetchBoard, itemKey, itemName, pickBadgeItem, compact, fmt };
})(self);
