(async function () {
  const api = TF.api;
  const link = document.getElementById('link');
  const msg = document.getElementById('msg');
  const badge = document.getElementById('badge');
  const badgeMsg = document.getElementById('badgeMsg');

  function say(el, text, ok) { el.textContent = text; el.className = 'msg ' + (ok ? 'ok' : 'err'); }

  let s = await TF.getSettings();
  if (s.token) link.value = s.base + '/board/' + s.token;

  async function loadBadgeOptions() {
    badge.length = 1;
    if (!s.token) return;
    try {
      const data = await TF.fetchBoard(s);
      (data.items || []).forEach(it => {
        const o = document.createElement('option');
        o.value = TF.itemKey(it);
        o.textContent = TF.itemName(it) + ' — ' + TF.fmt(it.last_value);
        badge.append(o);
      });
      badge.value = s.badgeKey || '';
      if (badge.value !== (s.badgeKey || '')) badge.value = '';
    } catch (e) {}
  }

  document.getElementById('save').onclick = async () => {
    const p = TF.parseBoardLink(link.value, s.base || (self.TF_CONFIG || {}).base);
    if (!p || !p.base) { say(msg, 'لینک معتبر نیست. لینک کامل تابلو را از پنل کپی کنید.', false); return; }
    // سایت دیگری غیر از سایت پیش‌فرض: اول اجازهٔ دسترسی (باید داخل همان کلیک صدا زده شود)
    try {
      const granted = await api.permissions.request({ origins: [p.base + '/*'] });
      if (!granted) { say(msg, 'اجازهٔ دسترسی به این سایت داده نشد.', false); return; }
    } catch (e) {}
    say(msg, 'در حال بررسی…', true);
    try {
      const data = await TF.fetchBoard({ base: p.base, token: p.token });
      if (!data.ok) throw new Error();
      await api.storage.local.set({ base: p.base, token: p.token, badgeKey: '', lastBoard: null });
      s = await TF.getSettings();
      say(msg, '✅ ذخیره شد — ' + (data.items || []).length.toLocaleString('fa-IR') + ' نرخ پیدا شد.', true);
      loadBadgeOptions();
    } catch (e) {
      say(msg, e.code === 404 ? 'این لینک تابلو نامعتبر یا منقضی شده است.' : 'اتصال به سرور برقرار نشد.', false);
    }
  };

  badge.onchange = async () => {
    await api.storage.local.set({ badgeKey: badge.value });
    say(badgeMsg, '✅ ذخیره شد', true);
  };

  loadBadgeOptions();
})();
