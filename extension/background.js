// service worker (Chrome/Edge/Safari) یا background script (Firefox):
// هر دقیقه نرخ منتخب را روی آیکن افزونه می‌نویسد
if (typeof importScripts === 'function' && !self.TF) importScripts('config.js', 'common.js');

const COLORS = { up: '#16a34a', down: '#dc2626', flat: '#475569', new: '#475569' };

async function refreshBadge() {
  const action = TF.api.action;
  const s = await TF.getSettings();
  if (!s.token || !s.base) {
    await action.setBadgeText({ text: '?' });
    await action.setBadgeBackgroundColor({ color: '#94a3b8' });
    await action.setTitle({ title: 'تابلو نرخ — لینک تابلو را در تنظیمات وارد کنید' });
    return;
  }
  try {
    const data = await TF.fetchBoard(s);
    if (!data.ok) throw new Error(data.msg || 'error');
    const it = TF.pickBadgeItem(data.items, s.badgeKey);
    if (!it) { await action.setBadgeText({ text: '' }); return; }
    const dir = (it.change && it.change.dir) || 'new';
    await action.setBadgeText({ text: TF.compact(it.last_value) });
    await action.setBadgeBackgroundColor({ color: COLORS[dir] || COLORS.flat });
    if (action.setBadgeTextColor) { try { await action.setBadgeTextColor({ color: '#ffffff' }); } catch (e) {} }
    const pct = it.change && it.change.pct ? ' ' + (dir === 'down' ? '▼' : '▲') + Math.abs(it.change.pct).toFixed(2) + '%' : '';
    await action.setTitle({ title: TF.itemName(it) + ': ' + TF.fmt(it.last_value) + pct });
    await TF.api.storage.local.set({ lastBoard: data, lastFetch: Date.now() });
  } catch (e) {
    await action.setBadgeText({ text: e.code === 404 ? '!' : '…' });
    await action.setBadgeBackgroundColor({ color: '#94a3b8' });
    await action.setTitle({ title: e.code === 404 ? 'تابلو نرخ — لینک تابلو نامعتبر است' : 'تابلو نرخ — اتصال برقرار نیست' });
  }
}

function ensureAlarm() {
  TF.api.alarms.create('tf-refresh', { periodInMinutes: 1 });
}

TF.api.runtime.onInstalled.addListener(async details => {
  ensureAlarm();
  refreshBadge();
  const s = await TF.getSettings();
  if (details.reason === 'install' && !s.token) TF.api.runtime.openOptionsPage();
});
TF.api.runtime.onStartup.addListener(() => { ensureAlarm(); refreshBadge(); });
TF.api.alarms.onAlarm.addListener(a => { if (a.name === 'tf-refresh') refreshBadge(); });
TF.api.storage.onChanged.addListener(changes => {
  if (changes.token || changes.base || changes.badgeKey) refreshBadge();
});
TF.api.runtime.onMessage.addListener((msg) => { if (msg && msg.type === 'refresh') refreshBadge(); });
