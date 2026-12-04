/* TeleFilter panel UI */
let groups = [], cfgMap = {};
let selGroupId = null, selTopicId = null;
let tgTopicsByGroup = {};
let expandedGroups = new Set();
let tgOk = false, forumOk = false, botStatus = 'stopped', hasSession = false;
let needsApi = false, needsTelethon = false;
let isAdmin = window.TF_IS_ADMIN === true || window.TF_IS_ADMIN === 'true';
let loginMdl, settingsMdl, createMdl, setupMdl, adminMdl, linkGroupMdl, createGroupMdl;
let qrPollTimer = null;

document.addEventListener('DOMContentLoaded', async () => {
  loginMdl = new bootstrap.Modal(document.getElementById('loginModal'));
  settingsMdl = new bootstrap.Modal(document.getElementById('settingsModal'));
  createMdl = new bootstrap.Modal(document.getElementById('createModal'));
  setupMdl = new bootstrap.Modal(document.getElementById('setupModal'));
  adminMdl = new bootstrap.Modal(document.getElementById('adminModal'));
  linkGroupMdl = new bootstrap.Modal(document.getElementById('linkGroupModal'));
  createGroupMdl = new bootstrap.Modal(document.getElementById('createGroupModal'));

  document.addEventListener('click', e => {
    if (!e.target.closest('#userPill') && !e.target.closest('#userMenu'))
      document.getElementById('userMenu').style.display = 'none';
  });

  await loadConfigFromServer();
  await runOnboarding();
});

async function loadConfigFromServer() {
  const cfg = await (await fetch('/api/config')).json();
  groups = cfg.groups || [];
  cfgMap = buildCfgMapFromGroups(groups);
  await loadApiConnections();
}

function buildCfgMapFromGroups(grps) {
  const m = {};
  for (const g of grps) {
    for (const t of g.topics || []) {
      const sources = (t.sources || []).map(s => serializeSource({ ...s, filters: normalizeFilters(s.filters) }));
      m[cfgKey(g.id, t.topic_id)] = {
        sources,
        chart_enabled: !!t.chart_enabled,
        forward_enabled: t.forward_enabled !== false,
        chart_message_enabled: t.chart_message_enabled !== false,
        public_chart_enabled: t.public_chart_enabled !== false && !!t.chart_enabled,
        forum_rate_enabled: !!t.forum_rate_enabled,
        chart_label: t.chart_label || '',
        skip_unchanged: t.skip_unchanged !== false,
        chart_days: [1, 3, 7, 15].includes(parseInt(t.chart_days)) ? parseInt(t.chart_days) : 7,
        chart_order: Number.isFinite(parseInt(t.chart_order)) ? parseInt(t.chart_order) : 0,
        check_interval: normCheckInterval(t.check_interval),
        max_change_percent: Number.isFinite(parseFloat(t.max_change_percent)) ? parseFloat(t.max_change_percent) : 10,
      };
    }
  }
  return m;
}

function cfgKey(gid, tid) { return `${gid}:${tid}`; }

// سورس تلگرام یا API — فیلدهای API فقط برای type=api نگه داشته می‌شوند
function serializeSource(s) {
  const out = {
    type: s.type === 'api' ? 'api' : 'telegram',
    chat: s.chat || '',
    filters: s.filters || [],
    value_regex: s.value_regex || '',
    enabled: s.enabled !== false,
    clean_text: !!s.clean_text,
    value_formula: (s.value_formula || '').trim(),
  };
  if (out.type === 'api') {
    out.connection = s.connection || '';
    out.endpoint = s.endpoint || '';
    out.value_path = s.value_path || '';
    out.time_path = s.time_path || '';
  }
  return out;
}

// بازه‌های زمان‌بندی پردازش تاپیک (دقیقه) — ۰ = لحظه‌ای
const CHECK_INTERVALS = [0, 1, 2, 5, 10, 15, 30, 45, 60, 90, 120];

function normCheckInterval(v) {
  const n = parseInt(v);
  return CHECK_INTERVALS.includes(n) ? n : 0;
}

function intervalLabel(m) {
  if (!m) return 'لحظه‌ای — پردازش هر پیام';
  const t = (m >= 60 && m % 60 === 0) ? `${m / 60} ساعت` : `${m} دقیقه`;
  return `هر ${t} — فقط آخرین پیام`;
}

function groupIsForum(g) {
  if (!g) return false;
  if (g.is_forum === true) return true;
  if (g.is_forum === false) return false;
  const topics = tgTopicsByGroup[g.id];
  if (topics?.length) return topics.some(t => t.id > 0);
  return false;
}

function ensureCfg() {
  const k = cfgKey(selGroupId, selTopicId);
  if (!cfgMap[k]) cfgMap[k] = {
    sources: [], chart_enabled: false, chart_label: '',
    forward_enabled: true, chart_message_enabled: true, public_chart_enabled: false,
    forum_rate_enabled: false,
    skip_unchanged: true, chart_days: 7, chart_order: 0, max_change_percent: 10,
    check_interval: 0,
  };
  if (cfgMap[k].check_interval === undefined) cfgMap[k].check_interval = 0;
  if (cfgMap[k].chart_enabled === undefined) cfgMap[k].chart_enabled = false;
  if (cfgMap[k].forward_enabled === undefined) cfgMap[k].forward_enabled = true;
  if (cfgMap[k].chart_message_enabled === undefined) cfgMap[k].chart_message_enabled = true;
  if (cfgMap[k].public_chart_enabled === undefined) cfgMap[k].public_chart_enabled = !!cfgMap[k].chart_enabled;
  if (cfgMap[k].forum_rate_enabled === undefined) cfgMap[k].forum_rate_enabled = false;
  if (cfgMap[k].chart_label === undefined) cfgMap[k].chart_label = '';
  if (cfgMap[k].skip_unchanged === undefined) cfgMap[k].skip_unchanged = true;
  if (!cfgMap[k].chart_days) cfgMap[k].chart_days = 7;
  if (cfgMap[k].chart_order === undefined) cfgMap[k].chart_order = 0;
  if (cfgMap[k].max_change_percent === undefined) cfgMap[k].max_change_percent = 10;
  return cfgMap[k];
}

async function runOnboarding() {
  await refreshStatus();
  if (needsApi) {
    renderTree();
    showToast('ادمین: API تلگرام را در setup سرور تنظیم کنید', 'warning');
    return;
  }
  if (needsTelethon) {
    openTelethonSetup(true);
    return;
  }
  await bootMain();
}

async function refreshStatus() {
  try {
    const s = await (await fetch('/api/status')).json();
    tgOk = s.connected;
    forumOk = s.has_forum_api;
    botStatus = s.bot;
    hasSession = !!s.has_session;
    needsApi = !!s.needs_api;
    needsTelethon = !!s.needs_telethon;
    if (s.is_admin !== undefined) isAdmin = !!s.is_admin;
    window._sourcesConfigured = s.sources_configured ?? 0;
    updateConnBadge();
  } catch { /* silent */ }
}

async function showForwarderLogs() {
  try {
    const d = await (await fetch('/api/forwarder/logs?n=40')).json();
    const lines = (d.logs || []).slice(-12).join('\n') || 'لاگی موجود نیست';
    showToast(lines.slice(0, 200), 'danger');
  } catch {
    showToast('خطا در خواندن لاگ فوروارد', 'danger');
  }
}

let statusPollTimer = null;

function startStatusPolling() {
  if (statusPollTimer) clearTimeout(statusPollTimer);
  const schedule = () => {
    const delay = (hasSession && botStatus !== 'running') ? 2500 : 30000;
    statusPollTimer = setTimeout(async () => {
      await refreshStatus();
      schedule();
    }, delay);
  };
  schedule();
  setTimeout(refreshStatus, 4000);
  setTimeout(refreshStatus, 9000);
}

function updateConnBadge() {
  const b = document.getElementById('connBadge');
  if (hasSession && botStatus === 'running') {
    b.className = 'tbadge ok';
    const srcHint = (window._sourcesConfigured === 0) ? ' — سورسی ذخیره نشده' : '';
    b.innerHTML = `<i class="bi bi-circle-fill dot"></i> فوروارد فعال${srcHint}`;
    b.onclick = null;
    b.style.cursor = 'default';
  } else if (hasSession && String(botStatus).startsWith('crashed')) {
    b.className = 'tbadge err';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> فوروارد خطا — کلیک برای جزئیات';
    b.onclick = () => showForwarderLogs();
    b.style.cursor = 'pointer';
  } else if (hasSession && !tgOk) {
    b.className = 'tbadge warn';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> تکمیل اتصال';
    b.onclick = () => openTelethonSetup(false);
    b.style.cursor = 'pointer';
  } else if (hasSession) {
    b.className = 'tbadge warn';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> در حال راه‌اندازی…';
    b.onclick = null;
    b.style.cursor = 'default';
  } else if (needsTelethon) {
    b.className = 'tbadge warn';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> تکمیل اتصال';
    b.onclick = () => openTelethonSetup(false);
    b.style.cursor = 'pointer';
  } else if (tgOk) {
    b.className = 'tbadge ok';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> متصل';
    b.onclick = null;
  } else {
    b.className = 'tbadge err';
    b.innerHTML = '<i class="bi bi-circle-fill dot"></i> اتصال';
    b.onclick = () => openTelethonSetup(false);
    b.style.cursor = 'pointer';
  }
}

async function openTelethonSetup(auto) {
  stopQrPoll();
  loginMdl.show();
  showLoginView('loading');
  hideLoginErrors();
  try {
    const d = await (await fetch('/api/auth/prepare', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    })).json();
    if (d.already) {
      loginMdl.hide();
      await onLoginSuccess();
      return;
    }
    if (!d.ok) {
      showToast(d.error || 'خطا در اتصال', 'danger');
      showLoginView('phone');
      setLoginBtn('ارسال کد', doSendCode);
      return;
    }
    if (d.step === 'code') {
      const name = d.first_name || 'کاربر';
      const hint = d.masked_phone ? ` (${d.masked_phone})` : '';
      document.getElementById('loginSubtitle2').textContent =
        d.auto_code
          ? `${name}، کد به تلگرام شما ارسال شد${hint} — همان اکانتی که با آن وارد شدی.`
          : 'کد ۵ رقمی را وارد کن';
      showLoginView('code');
      setLoginBtn('تأیید کد', doVerifyCode);
      document.getElementById('loginBtn').disabled = false;
      setTimeout(() => document.getElementById('loginCode').focus(), 200);
      return;
    }
    if (d.step === 'qr') {
      const name = d.first_name || 'کاربر';
      document.getElementById('qrHint').textContent =
        `${name}، در اپ تلگرام همان اکانت را تأیید کن (بدون وارد کردن شماره)`;
      showLoginView('qr', d.qr_url);
      startQrPoll();
      return;
    }
    showLoginView('phone');
    setLoginBtn('ارسال کد', doSendCode);
  } catch {
    showToast('خطای شبکه', 'danger');
    showLoginView('phone');
    setLoginBtn('ارسال کد', doSendCode);
  }
}

function stopQrPoll() {
  if (qrPollTimer) {
    clearInterval(qrPollTimer);
    qrPollTimer = null;
  }
}

function startQrPoll() {
  stopQrPoll();
  qrPollTimer = setInterval(async () => {
    try {
      const d = await (await fetch('/api/auth/qr_status')).json();
      if (d.ok && d.done) {
        stopQrPoll();
        loginMdl.hide();
        await onLoginSuccess();
      } else if (d.error) {
        stopQrPoll();
        showToast(d.error, 'danger');
        showPhoneLoginFallback();
      }
    } catch { /* retry */ }
  }, 2000);
}

function showPhoneLoginFallback() {
  stopQrPoll();
  showLoginView('phone');
  setLoginBtn('ارسال کد', doSendCode);
  document.getElementById('loginBtn').disabled = false;
  setTimeout(() => document.getElementById('loginPhone').focus(), 200);
}

function showLoginView(mode, qrUrl) {
  ['loginLoading', 'lstepQr', 'lstep1', 'lstep2', 'lstep3'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const ind = document.getElementById('loginStepIndicator');
  const btn = document.getElementById('loginBtn');
  if (mode === 'loading') {
    document.getElementById('loginLoading').classList.add('active');
    if (ind) ind.style.display = 'none';
    if (btn) btn.style.display = 'none';
  } else if (mode === 'qr') {
    document.getElementById('lstepQr').classList.add('active');
    document.getElementById('qrImage').src =
      'https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=' + encodeURIComponent(qrUrl || '');
    if (ind) ind.style.display = 'none';
    if (btn) btn.style.display = 'none';
  } else if (mode === 'code') {
    document.getElementById('lstep2').classList.add('active');
    if (ind) {
      ind.style.display = 'flex';
      ind.classList.add('compact');
    }
    showLoginStep(2);
    if (btn) btn.style.display = '';
  } else if (mode === 'phone') {
    document.getElementById('lstep1').classList.add('active');
    if (ind) {
      ind.style.display = 'flex';
      ind.classList.remove('compact');
    }
    showLoginStep(1);
    if (btn) btn.style.display = '';
  }
}

function onBadgeClick() {
  if (needsTelethon || !hasSession) openTelethonSetup(false);
}

function chartHtml(chart) {
  const maxC = Math.max(1, ...(chart || []).map(x => x.count));
  return (chart || []).map(x => {
    const h = Math.round((x.count / maxC) * 100);
    return `<div class="dash-bar-wrap" title="${x.date}: ${x.count}">
      <div class="dash-bar" style="height:${h}%"></div>
      <span class="dash-bar-lbl">${x.date.slice(5)}</span></div>`;
  }).join('') || '<span class="text-muted">هنوز داده‌ای نیست</span>';
}

function hideMainPanels() {
  document.getElementById('dashboardPanel').style.display = 'none';
  document.getElementById('groupDetailPanel').style.display = 'none';
  document.getElementById('topicDetail').style.display = 'none';
}

// ── Dashboard (کل حساب) ───────────────────────────────
async function loadDashboard() {
  hideMainPanels();
  const el = document.getElementById('dashboardPanel');
  el.style.display = 'block';
  selGroupId = null;
  selTopicId = null;
  renderTree();
  try {
    const s = await (await fetch('/api/dashboard/stats')).json();
    el.innerHTML = `
      <h5 class="mb-3" style="font-weight:700;color:#1e293b"><i class="bi bi-speedometer2 me-2"></i>داشبورد</h5>
      <div class="dash-grid">
        <div class="dash-card"><div class="dash-num">${s.groups || 0}</div><div class="dash-lbl">گروه</div></div>
        <div class="dash-card"><div class="dash-num">${s.topics || 0}</div><div class="dash-lbl">Topic</div></div>
        <div class="dash-card"><div class="dash-num">${s.sources || 0}</div><div class="dash-lbl">سورس</div></div>
        <div class="dash-card"><div class="dash-num">${s.filters || 0}</div><div class="dash-lbl">عبارت فیلتر</div></div>
        <div class="dash-card accent"><div class="dash-num">${s.forwards_today || 0}</div><div class="dash-lbl">فوروارد امروز</div></div>
        <div class="dash-card"><div class="dash-num">${s.forwards_total || 0}</div><div class="dash-lbl">کل فوروارد</div></div>
      </div>
      <div class="dash-chart-box">
        <div class="dash-chart-title"><i class="bi bi-bar-chart-fill"></i> فوروارد ۷ روز اخیر (همه گروه‌ها)</div>
        <div class="dash-chart">${chartHtml(s.chart)}</div>
      </div>
      <p class="dash-hint">روی نام گروه کلیک کنید — با + کنار گروه، Topics را باز کنید.</p>`;
  } catch {
    el.innerHTML = '<p class="text-muted">خطا در بارگذاری آمار</p>';
  }
}

// ── داشبورد گروه ───────────────────────────────────────
async function loadGroupDashboard(gid) {
  hideMainPanels();
  const el = document.getElementById('groupDetailPanel');
  el.style.display = 'block';
  const g = groups.find(x => x.id === gid);
  if (!g) return;
  el.innerHTML = '<div class="text-muted py-3"><i class="bi bi-hourglass-split spin"></i></div>';
  try {
    const [statsRes, infoRes] = await Promise.all([
      fetch(`/api/dashboard/stats?group_id=${encodeURIComponent(gid)}`),
      fetch(`/api/groups/${encodeURIComponent(gid)}/info`),
    ]);
    const s = await statsRes.json();
    const info = await infoRes.json();
    const topics = tgTopicsByGroup[gid] || [];
    const title = (info.ok && info.title) ? info.title : g.title;
    const about = (info.ok && info.about) ? info.about : '';
    const membersCount = info.members_count != null ? info.members_count : '—';
    const membersHtml = (info.participants || []).map(p => `
      <div class="member-row d-flex justify-content-between align-items-center gap-2">
        <span>${esc(p.name)}${p.username ? ` <span class="text-muted">@${esc(p.username)}</span>` : ''}</span>
        <span class="d-flex align-items-center gap-1">
          ${p.is_bot ? '<span class="badge bg-secondary">bot</span>' : ''}
          ${!p.is_bot ? `<button type="button" class="btn btn-sm btn-outline-danger py-0 px-1" title="حذف از گروه"
            onclick="removeGroupMember('${gid}',${p.id})"><i class="bi bi-person-x"></i></button>` : ''}
        </span>
      </div>`).join('') || '<p class="text-muted small mb-0">لیست اعضا در دسترس نیست — اکانت شما باید ادمین گروه باشد.</p>';
    const topicMini = (s.topic_list || []).map(t => {
      const tg = topics.find(x => x.id === t.topic_id);
      const name = tg?.title || t.name || `Topic ${t.topic_id}`;
      return `<div class="topic-mini-row" onclick="selectTopic('${gid}',${t.topic_id})">
        <span><i class="bi bi-hash text-primary me-1"></i>${esc(name)}</span>
        <span class="text-muted">${t.sources} سورس</span></div>`;
    }).join('') || '<p class="text-muted small mb-0">هنوز Topic با سورس ندارید.</p>';
    el.innerHTML = `
      <div class="group-profile-hdr">
        <div class="group-profile-icon"><i class="bi bi-people-fill"></i></div>
        <div style="flex:1">
          <h5 class="mb-1" style="font-weight:700">${esc(title)}</h5>
          <div class="text-muted" style="font-size:.8rem">ID: <span dir="ltr">${esc(g.telegram_id)}</span>
            · ${membersCount} عضو
            · ${g.origin === 'created' ? 'ساخته‌شده' : 'متصل'}</div>
          ${about ? `<p class="mt-2 mb-0" style="font-size:.85rem;color:#475569;line-height:1.7">${esc(about)}</p>` : ''}
        </div>
        <div class="d-flex flex-column gap-1">
          <button class="btn btn-sm btn-outline-secondary" onclick="goHome()"><i class="bi bi-grid me-1"></i>داشبورد کل</button>
          <button class="btn btn-sm btn-outline-danger" onclick="deleteGroupFromList('${gid}')"><i class="bi bi-trash me-1"></i>حذف از لیست</button>
        </div>
      </div>
      <div class="alert alert-light border mb-3 py-2" style="font-size:.78rem">
        <i class="bi bi-info-circle me-1"></i>
        فوروارد با <strong>اکانت شخصی</strong> شما انجام می‌شود (نه ربات). باید عضو گروه مقصد باشید و پس از تنظیم سورس‌ها <strong>ذخیره تغییرات</strong> بزنید.
      </div>
      <div class="dash-grid">
        <div class="dash-card"><div class="dash-num">${s.topics || 0}</div><div class="dash-lbl">Topic</div></div>
        <div class="dash-card"><div class="dash-num">${s.sources || 0}</div><div class="dash-lbl">سورس</div></div>
        <div class="dash-card"><div class="dash-num">${s.filters || 0}</div><div class="dash-lbl">فیلتر</div></div>
        <div class="dash-card accent"><div class="dash-num">${s.forwards_today || 0}</div><div class="dash-lbl">فوروارد امروز</div></div>
        <div class="dash-card"><div class="dash-num">${s.forwards_total || 0}</div><div class="dash-lbl">فوروارد این گروه</div></div>
        <div class="dash-card"><div class="dash-num">${topics.length}</div><div class="dash-lbl">Topic در تلگرام</div></div>
      </div>
      <div class="dash-chart-box mb-3">
        <div class="dash-chart-title"><i class="bi bi-bar-chart-fill"></i> فوروارد این گروه — ۷ روز</div>
        <div class="dash-chart">${chartHtml(s.chart)}</div>
      </div>
      <div class="members-box mb-3">
        <h6 style="font-size:.85rem;font-weight:600;color:#334155"><i class="bi bi-person-lines-fill me-1"></i>اعضا</h6>
        <div class="d-flex gap-2 mb-2">
          <input type="text" class="form-control form-control-sm" id="inviteMemberInput" dir="ltr"
            placeholder="@username یا شناسه عددی">
          <button type="button" class="btn btn-sm btn-primary" onclick="inviteGroupMember('${gid}')">افزودن</button>
        </div>
        <div class="members-list">${membersHtml}</div>
      </div>
      <div class="topic-mini-list">
        <h6 style="font-size:.85rem;font-weight:600;color:#334155"><i class="bi bi-hash me-1"></i>Topics و سورس‌ها</h6>
        ${topicMini}
      </div>`;
  } catch {
    el.innerHTML = '<p class="text-danger">خطا در بارگذاری</p>';
  }
}

// ── Tree sidebar (آکاردئون) ───────────────────────────
function toggleGroupExpand(gid, ev) {
  if (ev) ev.stopPropagation();
  if (expandedGroups.has(gid)) expandedGroups.delete(gid);
  else {
    expandedGroups.add(gid);
    syncTopicsForGroup(gid);
  }
  renderTree();
}

function renderTree() {
  const el = document.getElementById('treeList');
  if (needsApi) {
    el.innerHTML = '<div class="sidebar-msg"><i class="bi bi-key-fill"></i>API توسط ادمین سرور تنظیم نشده.</div>';
    return;
  }
  if (needsTelethon) {
    el.innerHTML = '<div class="sidebar-msg"><i class="bi bi-phone-fill"></i>در حال تکمیل اتصال تلگرام…</div>';
    return;
  }
  if (!groups.length) {
    el.innerHTML = `<div class="sidebar-msg"><i class="bi bi-folder-plus"></i>هنوز گروهی ندارید.<br>
      <button class="btn btn-sm btn-primary mt-2" onclick="openLinkGroup()">افزودن گروه</button></div>`;
    return;
  }
  el.innerHTML = groups.map(g => {
    const topics = tgTopicsByGroup[g.id] || (groupIsForum(g) ? [] : [{ id: 0, title: 'چت اصلی' }]);
    const isOpen = expandedGroups.has(g.id);
    const gActive = selGroupId === g.id && !selTopicId;
    const forum = groupIsForum(g);
    const topicRows = topics.map(t => {
      const cnt = (cfgMap[cfgKey(g.id, t.id)] || {}).sources?.length || 0;
      const active = selGroupId === g.id && selTopicId === t.id;
      return `<div class="topic-row child ${active ? 'active' : ''}" onclick="selectTopic('${g.id}',${t.id})">
        <div class="t-name">${esc(t.title)}</div>
        <span class="t-src-badge ${cnt ? '' : 'empty'}">${cnt ? cnt + ' سورس' : '—'}</span></div>`;
    }).join('');
    return `<div class="group-block">
      <div class="group-row ${gActive ? 'active' : ''}">
        <button type="button" class="group-expand ${isOpen ? 'open' : ''}" onclick="toggleGroupExpand('${g.id}', event)" title="نمایش Topics">
          <i class="bi bi-chevron-left"></i></button>
        <button type="button" class="group-title-btn" onclick="selectGroup('${g.id}')">
          <div class="t-name">${esc(g.title)}</div>
          <div class="t-meta">${forum ? topics.length + ' topic' : 'گروه/کانال عادی'} · ${g.origin === 'created' ? 'ساخته‌شده' : 'متصل'}</div>
        </button>
        <div class="group-actions">
          ${forum ? `<button type="button" class="btn-group-mini" title="Topic جدید" onclick="openCreateTopic('${g.id}', event)"><i class="bi bi-hash"></i></button>` : ''}
        </div>
      </div>
      <div class="topics-collapse ${isOpen ? 'open' : ''}">${topicRows || '<div class="sidebar-msg" style="padding:.45rem 1rem .45rem 2.2rem;font-size:.72rem">Topic ندارد — # را بزنید</div>'}</div>
    </div>`;
  }).join('');
}

function selectGroup(gid) {
  selGroupId = gid;
  selTopicId = null;
  renderTree();
  loadGroupDashboard(gid);
}

function selectTopic(gid, tid) {
  selGroupId = gid;
  selTopicId = tid;
  expandedGroups.add(gid);
  renderTree();
  renderTopicDetail();
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function syncTopicsForGroup(gid, maxAttempts = 1) {
  if (!tgOk) return;
  const icon = document.getElementById('syncIcon');
  if (icon) icon.className = 'bi bi-arrow-clockwise spin';
  try {
    for (let i = 0; i < maxAttempts; i++) {
      const d = await (await fetch(`/api/telegram/topics?group_id=${encodeURIComponent(gid)}`)).json();
      if (d.topics) {
        tgTopicsByGroup[gid] = d.topics;
        const g = groups.find(x => x.id === gid);
        if (g && d.is_forum !== undefined) g.is_forum = d.is_forum;
        renderTree();
      }
      if (i < maxAttempts - 1) await sleep(450);
    }
  } catch { /* silent */ }
  if (icon) icon.className = 'bi bi-arrow-clockwise';
}

async function syncAllTopics() {
  for (const g of groups) await syncTopicsForGroup(g.id);
}

// ── Groups ──────────────────────────────────────────────
function openLinkGroup() {
  if (needsTelethon || (hasSession && !tgOk)) { openTelethonSetup(false); return; }
  document.getElementById('linkGroupList').innerHTML = '<div class="text-muted py-2">در حال بارگذاری…</div>';
  linkGroupMdl.show();
  loadLinkCandidates();
}

async function loadLinkCandidates() {
  const box = document.getElementById('linkGroupList');
  try {
    const d = await (await fetch('/api/telegram/dialogs')).json();
    if (!d.dialogs?.length) {
      box.innerHTML = '<p class="text-muted">گروهی یافت نشد.</p>';
      return;
    }
    box.innerHTML = d.dialogs.map(di => {
      const kindLbl = di.kind === 'channel' ? 'کانال' : (di.is_forum ? 'Forum' : 'گروه');
      return `
      <div class="link-row ${di.already_linked ? 'disabled' : ''}" data-id="${di.id}" data-title="${esc(di.title)}"
        data-forum="${di.is_forum ? '1' : '0'}">
        <div><strong>${esc(di.title)}</strong><br><small class="text-muted">${di.id} · ${kindLbl}</small></div>
        ${di.already_linked ? '<span class="badge bg-secondary">اضافه شده</span>' : '<i class="bi bi-plus-lg"></i>'}
      </div>`;
    }).join('');
    box.querySelectorAll('.link-row:not(.disabled)').forEach(el => {
      el.onclick = () => doLinkGroup(
        parseInt(el.dataset.id, 10),
        el.dataset.title,
        el.dataset.forum === '1',
      );
    });
  } catch {
    box.innerHTML = '<p class="text-danger">خطا در دریافت لیست</p>';
  }
}

async function doLinkGroup(tid, title, isForum = false) {
  const d = await (await fetch('/api/groups/link', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ telegram_id: tid, title, is_forum: !!isForum }),
  })).json();
  if (d.ok) {
    await loadConfigFromServer();
    linkGroupMdl.hide();
    showToast('گروه اضافه شد ✓', 'success');
    await syncTopicsForGroup(d.group.id, 5);
    selectGroup(d.group.id);
  }
}

function openCreateGroup() {
  document.getElementById('newGroupTitle').value = '';
  createGroupMdl.show();
}

async function doCreateGroup() {
  const title = document.getElementById('newGroupTitle').value.trim();
  if (!title) return;
  const btn = document.getElementById('createGroupBtn');
  btn.disabled = true;
  try {
    const forum = document.getElementById('newGroupForum')?.checked !== false;
    const d = await (await fetch('/api/groups/create', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, forum }),
    })).json();
    if (d.ok) {
      await loadConfigFromServer();
      createGroupMdl.hide();
      showToast('گروه ساخته شد ✓', 'success');
      await syncTopicsForGroup(d.group.id, 5);
      selectGroup(d.group.id);
    } else showToast(d.msg || 'خطا', 'danger');
  } catch { showToast('خطای شبکه', 'danger'); }
  btn.disabled = false;
}

// ── Login ───────────────────────────────────────────────
function showLoginStep(n) {
  const compact = document.getElementById('loginStepIndicator')?.classList.contains('compact');
  const map = compact ? { 2: 1, 3: 2 } : { 1: 1, 2: 2, 3: 3 };
  const visual = map[n] || n;
  [1, 2, 3].forEach(i => {
    const d = document.getElementById(`sd${i}`);
    if (!d) return;
    if (compact && i === 3) {
      d.style.display = 'none';
      return;
    }
    d.style.display = '';
    d.classList.toggle('active', i === visual);
    d.classList.toggle('done', i < visual);
  });
  const sl2 = document.getElementById('sl2');
  if (sl2) sl2.classList.toggle('done', visual > 1);
  document.getElementById('sl1')?.classList.toggle('done', visual > 1);
}

function setLoginBtn(label, fn) {
  const b = document.getElementById('loginBtn');
  b.textContent = label;
  b.onclick = fn;
}

function hideLoginErrors() {
  ['err1', 'err2', 'err3'].forEach(id => document.getElementById(id).style.display = 'none');
}

function showLoginError(step, msg) {
  const el = document.getElementById(`err${step}`);
  el.textContent = msg;
  el.style.display = 'block';
}

function setBtnLoading(t) {
  const b = document.getElementById('loginBtn');
  b.disabled = true;
  b.innerHTML = `<i class="bi bi-hourglass-split spin me-1"></i>${t}`;
}

async function doSendCode() {
  const phone = document.getElementById('loginPhone').value.trim();
  if (!phone) { showLoginError(1, 'شماره را وارد کن'); return; }
  hideLoginErrors();
  setBtnLoading('در حال ارسال…');
  try {
    const d = await (await fetch('/api/auth/send_code', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ phone }),
    })).json();
    if (d.ok) {
      showLoginView('code');
      setLoginBtn('تأیید کد', doVerifyCode);
      document.getElementById('loginBtn').disabled = false;
      setTimeout(() => document.getElementById('loginCode').focus(), 100);
    } else {
      showLoginError(1, d.error || 'خطا');
      setLoginBtn('ارسال کد', doSendCode);
      document.getElementById('loginBtn').disabled = false;
    }
  } catch {
    showLoginError(1, 'خطای شبکه');
    setLoginBtn('ارسال کد', doSendCode);
    document.getElementById('loginBtn').disabled = false;
  }
}

async function doVerifyCode() {
  const code = document.getElementById('loginCode').value.trim();
  if (!code) { showLoginError(2, 'کد را وارد کن'); return; }
  hideLoginErrors();
  setBtnLoading('در حال تأیید…');
  try {
    const d = await (await fetch('/api/auth/verify_code', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    })).json();
    if (d.ok) await onLoginSuccess();
    else if (d.need_2fa) {
      document.getElementById('lstep3').classList.add('active');
      document.getElementById('loginStepIndicator').style.display = 'flex';
      document.getElementById('loginStepIndicator').classList.remove('compact');
      showLoginStep(3);
      setLoginBtn('تأیید رمز', doVerify2FA);
      document.getElementById('loginBtn').style.display = '';
      document.getElementById('loginBtn').disabled = false;
    } else {
      showLoginError(2, d.error || 'خطا');
      setLoginBtn('تأیید کد', doVerifyCode);
      document.getElementById('loginBtn').disabled = false;
    }
  } catch {
    showLoginError(2, 'خطای شبکه');
    setLoginBtn('تأیید کد', doVerifyCode);
    document.getElementById('loginBtn').disabled = false;
  }
}

async function doVerify2FA() {
  const pw = document.getElementById('login2fa').value;
  if (!pw) { showLoginError(3, 'رمز را وارد کن'); return; }
  hideLoginErrors();
  setBtnLoading('در حال تأیید…');
  try {
    const d = await (await fetch('/api/auth/verify_2fa', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: pw }),
    })).json();
    if (d.ok) await onLoginSuccess();
    else {
      showLoginError(3, d.error || 'خطا');
      setLoginBtn('تأیید رمز', doVerify2FA);
      document.getElementById('loginBtn').disabled = false;
    }
  } catch {
    showLoginError(3, 'خطای شبکه');
    setLoginBtn('تأیید رمز', doVerify2FA);
    document.getElementById('loginBtn').disabled = false;
  }
}

async function onLoginSuccess() {
  stopQrPoll();
  loginMdl.hide();
  showToast('اتصال برقرار شد — فوروارد خودکار فعال می‌شود ✓', 'success');
  needsTelethon = false;
  hasSession = true;
  await loadConfigFromServer();
  await refreshStatus();
  await bootMain();
}

async function ensure_client_refresh() {
  await fetch('/api/status');
}

// ── Settings ────────────────────────────────────────────
function openSettings() {
  if (!isAdmin) {
    showToast('API توسط ادمین سرور تنظیم می‌شود', 'warning');
    return;
  }
  settingsMdl.show();
}

function saveSettings() {
  settingsMdl.hide();
}

// ── Topics ──────────────────────────────────────────────
function openCreateTopic(gid, ev) {
  if (ev) ev.stopPropagation();
  const g = gid || selGroupId;
  if (!g) { showToast('گروه مشخص نیست', 'warning'); return; }
  const grp = groups.find(x => x.id === g);
  if (grp && !groupIsForum(grp)) {
    showToast('این گروه Forum نیست — روی «چت اصلی» سورس اضافه کنید', 'warning');
    return;
  }
  selGroupId = g;
  if (!tgOk) { openTelethonSetup(false); return; }
  document.getElementById('newTopicTitle').value = '';
  createMdl.show();
}

async function doCreateTopic() {
  const title = document.getElementById('newTopicTitle').value.trim();
  if (!title || !selGroupId) return;
  const btn = document.getElementById('createBtn');
  btn.disabled = true;
  try {
    const d = await (await fetch('/api/telegram/topics', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, group_id: selGroupId }),
    })).json();
    if (d.ok) {
      createMdl.hide();
      expandedGroups.add(selGroupId);
      await syncTopicsForGroup(selGroupId, 6);
      let tid = d.topic_id;
      if (!tid && tgTopicsByGroup[selGroupId]) {
        const found = [...tgTopicsByGroup[selGroupId]].reverse().find(t => t.title === title);
        if (found) tid = found.id;
      }
      if (tid) selectTopic(selGroupId, tid);
      else renderTree();
      showToast(`Topic «${title}» ساخته شد ✓`, 'success');
    } else showToast(d.msg || 'خطا', 'danger');
  } catch { showToast('خطای شبکه', 'danger'); }
  btn.disabled = false;
}

function syncTopics() {
  if (selGroupId) syncTopicsForGroup(selGroupId);
  else syncAllTopics();
}

// ── Sources & filters (topic detail) ────────────────────
function addSource() {
  ensureCfg().sources.push({
    chat: '', filters: [], value_regex: '', enabled: true, clean_text: false, value_formula: '',
  });
  renderTopicDetail();
  markDirty();
}

async function addApiSource() {
  await loadApiConnections();
  if (!apiConns.length) {
    showToast('اول یک اتصال API بسازید', 'warning');
    openApiConnections();
    return;
  }
  const c = apiConns[0];
  const p = apiPresets[c.provider] || {};
  ensureCfg().sources.push({
    type: 'api', chat: '', filters: [], value_regex: '', enabled: true, clean_text: false, value_formula: '',
    connection: c.id, endpoint: p.endpoint || '', value_path: p.value_path || '', time_path: p.time_path || '',
  });
  renderTopicDetail();
  markDirty();
}

function updateApiSource(si, field, val) {
  const src = ensureCfg().sources[si];
  src[field] = val;
  if (field === 'connection') {
    // پیش‌فرض‌های سرویس جدید را در فیلدهای خالی پر کن
    const c = apiConns.find(x => x.id === val);
    const p = (c && apiPresets[c.provider]) || {};
    for (const k of ['endpoint', 'value_path', 'time_path']) if (!src[k] && p[k]) src[k] = p[k];
    renderTopicDetail();
  }
  markDirty();
}

function renderApiSourceCard(src, si, isEnabled, cfg) {
  const conn = apiConns.find(c => c.id === src.connection);
  const opts = apiConns.map(c =>
    `<option value="${esc(c.id)}" ${c.id === src.connection ? 'selected' : ''}>${esc(c.name)}</option>`).join('');
  const minutes = normCheckInterval(cfg.check_interval) || apiDefaultPoll;
  const warn = !cfg.chart_enabled
    ? `<div class="small text-warning mt-1"><i class="bi bi-exclamation-triangle me-1"></i>برای ثبت نرخ، چارت و تالار نرخ‌ها، «چارت» تاپیک را روشن کنید.</div>` : '';
  return `
      <div class="source-card ${isEnabled ? '' : 'disabled'}">
        <div class="src-top">
          <label class="src-toggle form-check form-switch m-0">
            <input class="form-check-input" type="checkbox" ${isEnabled ? 'checked' : ''}
                   onchange="toggleSourceEnabled(${si}, this.checked)">
          </label>
          <i class="bi bi-plug-fill text-success"></i>
          <select class="form-select form-select-sm" onchange="updateApiSource(${si}, 'connection', this.value)">
            ${conn ? '' : '<option value="">— اتصال را انتخاب کنید —</option>'}${opts}
          </select>
          <button class="src-del" onclick="deleteSource(${si})"><i class="bi bi-x-circle-fill"></i></button>
        </div>
        <div class="src-regex">
          <div class="row g-2">
            <div class="col-12">
              <label class="small text-muted mb-1">Endpoint (مسیر یا آدرس کامل)</label>
              <input class="form-control form-control-sm" dir="ltr" value="${esc(src.endpoint || '')}"
                     oninput="updateApiSource(${si}, 'endpoint', this.value)" placeholder="/price/XAU/USD">
            </div>
            <div class="col-6">
              <label class="small text-muted mb-1">فیلد عدد در JSON</label>
              <input class="form-control form-control-sm" dir="ltr" value="${esc(src.value_path || '')}"
                     oninput="updateApiSource(${si}, 'value_path', this.value)" placeholder="price">
            </div>
            <div class="col-6">
              <label class="small text-muted mb-1">فیلد زمان (اختیاری)</label>
              <input class="form-control form-control-sm" dir="ltr" value="${esc(src.time_path || '')}"
                     oninput="updateApiSource(${si}, 'time_path', this.value)" placeholder="updatedAt">
            </div>
          </div>
          ${renderValueFormulaField(src, si)}
          <div class="small text-muted mt-2">
            <i class="bi bi-clock me-1"></i>هر ${minutes} دقیقه یک درخواست (≈ ${Math.ceil(60 / minutes)} در ساعت)
            ${conn && conn.hourly_limit ? ` — سقف «${esc(conn.name)}»: ${conn.hourly_limit} در ساعت` : ''}
          </div>
          ${warn}
          <div class="d-flex align-items-center gap-2 mt-2">
            <button class="btn btn-sm btn-outline-secondary" onclick="testApiSource(${si})">
              <i class="bi bi-play-fill"></i> تست
            </button>
            <span id="api_out_${si}" class="small"></span>
          </div>
          <pre id="api_raw_${si}" class="small mt-2 mb-0 d-none" dir="ltr" style="white-space:pre-wrap;max-height:140px;overflow:auto"></pre>
        </div>
      </div>`;
}

async function testApiSource(si) {
  const src = ensureCfg().sources[si];
  const outEl = document.getElementById(`api_out_${si}`);
  const rawEl = document.getElementById(`api_raw_${si}`);
  outEl.innerHTML = '<span class="text-muted">در حال درخواست…</span>';
  rawEl.classList.add('d-none');
  try {
    const d = await (await fetch('/api/api_sources/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        connection: src.connection, endpoint: src.endpoint,
        value_path: src.value_path, time_path: src.time_path,
        value_formula: src.value_formula || '',
      }),
    })).json();
    if (d.ok) {
      const formulaNote = (src.value_formula || '').trim() && d.raw_value != null && d.raw_value !== d.value
        ? ` <small class="text-muted">(خام: ${esc(String(d.raw_value))})</small>` : '';
      outEl.innerHTML = `<span class="text-success">✓ مقدار: <b>${esc(String(d.value))}</b>${formulaNote} <small class="text-muted" dir="ltr">${esc(d.time)}</small></span>`;
      rawEl.textContent = d.raw;
      rawEl.classList.remove('d-none');
    } else {
      outEl.innerHTML = `<span class="text-danger">✗ ${esc(d.msg || 'ناموفق')}</span>`;
    }
  } catch {
    outEl.innerHTML = '<span class="text-danger">خطای شبکه</span>';
  }
}

// ── API connections modal ───────────────────────────────
let apiConns = [], apiPresets = {}, apiDefaultPoll = 5, apiConnMdl = null;

async function loadApiConnections() {
  try {
    const d = await (await fetch('/api/api_connections')).json();
    apiConns = d.connections || [];
    apiPresets = d.presets || {};
    apiDefaultPoll = d.default_poll_minutes || 5;
  } catch { /* بدون اتصال، فهرست خالی */ }
}

async function openApiConnections() {
  apiConnMdl = apiConnMdl || new bootstrap.Modal(document.getElementById('apiConnModal'));
  await loadApiConnections();
  const sel = document.getElementById('ac_provider');
  sel.innerHTML = Object.entries(apiPresets)
    .map(([k, p]) => `<option value="${esc(k)}">${esc(p.name)}</option>`).join('');
  renderApiConnList();
  resetApiConnForm();
  apiConnMdl.show();
}

function renderApiConnList() {
  const el = document.getElementById('apiConnList');
  if (!apiConns.length) {
    el.innerHTML = '<div class="text-muted small">هنوز اتصالی ثبت نشده.</div>';
    return;
  }
  el.innerHTML = apiConns.map(c => {
    const over = c.hourly_limit && c.estimated_hourly > c.hourly_limit;
    return `
    <div class="d-flex align-items-center justify-content-between border rounded p-2 mb-2">
      <div>
        <div><b>${esc(c.name)}</b> <small class="text-muted" dir="ltr">${esc(c.base_url)}</small></div>
        <div class="small text-muted">
          کلید: <span dir="ltr">${esc(c.api_key_masked || '—')}</span> ·
          ${c.sources} سورس ·
          <span class="${over ? 'text-danger fw-bold' : ''}">≈ ${c.estimated_hourly} درخواست در ساعت${c.hourly_limit ? ` از ${c.hourly_limit}` : ''}</span>
          ${over ? ' — فاصله‌ی زمان‌بندی تاپیک‌ها را بیشتر کنید' : ''}
        </div>
      </div>
      <div class="d-flex gap-1">
        <button class="btn btn-sm btn-outline-primary" onclick="editApiConnection('${esc(c.id)}')"><i class="bi bi-pencil"></i></button>
        <button class="btn btn-sm btn-outline-danger" onclick="deleteApiConnection('${esc(c.id)}')"><i class="bi bi-trash"></i></button>
      </div>
    </div>`;
  }).join('');
}

function apiConnProviderChanged() {
  const p = apiPresets[document.getElementById('ac_provider').value] || {};
  if (document.getElementById('ac_id').value) return;  // در ویرایش مقادیر فعلی حفظ شود
  document.getElementById('ac_name').value = p.name && p.base_url ? p.name : '';
  document.getElementById('ac_base_url').value = p.base_url || '';
  document.getElementById('ac_auth_header').value = p.auth_header || '';
  document.getElementById('ac_hourly_limit').value = p.hourly_limit || 0;
}

function resetApiConnForm() {
  document.getElementById('apiConnFormTitle').textContent = 'اتصال جدید';
  document.getElementById('ac_id').value = '';
  document.getElementById('ac_api_key').value = '';
  document.getElementById('ac_key_hint').textContent = '';
  document.getElementById('ac_provider').value = 'goldapi';
  apiConnProviderChanged();
}

function editApiConnection(id) {
  const c = apiConns.find(x => x.id === id);
  if (!c) return;
  document.getElementById('apiConnFormTitle').textContent = `ویرایش «${c.name}»`;
  document.getElementById('ac_id').value = c.id;
  document.getElementById('ac_provider').value = c.provider;
  document.getElementById('ac_name').value = c.name;
  document.getElementById('ac_base_url').value = c.base_url;
  document.getElementById('ac_auth_header').value = c.auth_header;
  document.getElementById('ac_hourly_limit').value = c.hourly_limit;
  document.getElementById('ac_api_key').value = '';
  document.getElementById('ac_key_hint').textContent = c.api_key_masked
    ? `کلید فعلی: ${c.api_key_masked} — خالی بگذارید تا حفظ شود` : '';
}

async function saveApiConnection() {
  const body = {
    id: document.getElementById('ac_id').value,
    provider: document.getElementById('ac_provider').value,
    name: document.getElementById('ac_name').value,
    base_url: document.getElementById('ac_base_url').value,
    auth_header: document.getElementById('ac_auth_header').value,
    api_key: document.getElementById('ac_api_key').value,
    hourly_limit: parseInt(document.getElementById('ac_hourly_limit').value) || 0,
  };
  try {
    const d = await (await fetch('/api/api_connections', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })).json();
    if (!d.ok) { showToast(d.msg || 'خطا', 'danger'); return; }
    apiConns = d.connections || [];
    renderApiConnList();
    resetApiConnForm();
    if (selGroupId && selTopicId !== null && selTopicId !== undefined) renderTopicDetail();
    showToast('اتصال ذخیره شد ✓', 'success');
  } catch { showToast('خطای شبکه', 'danger'); }
}

async function deleteApiConnection(id) {
  if (!confirm('این اتصال حذف شود؟ سورس‌هایی که از آن استفاده می‌کنند غیرفعال می‌شوند.')) return;
  try {
    const d = await (await fetch(`/api/api_connections/${encodeURIComponent(id)}`, { method: 'DELETE' })).json();
    apiConns = d.connections || [];
    renderApiConnList();
    resetApiConnForm();
  } catch { showToast('خطای شبکه', 'danger'); }
}

function toggleSourceCleanText(si, val) {
  ensureCfg().sources[si].clean_text = !!val;
  markDirty();
}

function updateSourceRegex(si, val) {
  ensureCfg().sources[si].value_regex = val;
  markDirty();
}

function updateSourceFormula(si, val) {
  ensureCfg().sources[si].value_formula = val;
  markDirty();
}

function renderValueFormulaField(src, si) {
  return `
            <div class="mt-2">
              <label class="small text-muted mb-1">
                <i class="bi bi-calculator me-1"></i> فرمول (اختیاری) — <code dir="ltr">x</code> = عدد استخراج‌شده
              </label>
              <input class="form-control form-control-sm" dir="ltr"
                     value="${esc(src.value_formula || '')}"
                     oninput="updateSourceFormula(${si}, this.value)"
                     placeholder="مثلاً: x/10 یا x*1000">
            </div>`;
}

function toggleSourceEnabled(si, val) {
  ensureCfg().sources[si].enabled = !!val;
  renderTopicDetail();
  markDirty();
}

function toggleChartEnabled(val) {
  ensureCfg().chart_enabled = !!val;
  if (!val) ensureCfg().public_chart_enabled = false;
  else if (ensureCfg().public_chart_enabled === undefined) ensureCfg().public_chart_enabled = true;
  renderTopicDetail();
  markDirty();
}

function toggleForwardEnabled(val) {
  ensureCfg().forward_enabled = !!val;
  markDirty();
}

function toggleChartMessageEnabled(val) {
  ensureCfg().chart_message_enabled = !!val;
  markDirty();
}

function togglePublicChartEnabled(val) {
  ensureCfg().public_chart_enabled = !!val;
  markDirty();
}

function toggleForumRateEnabled(val) {
  ensureCfg().forum_rate_enabled = !!val;
  markDirty();
}

function updateChartLabel(val) {
  ensureCfg().chart_label = val;
  markDirty();
}

function toggleSkipUnchanged(val) {
  ensureCfg().skip_unchanged = !!val;
  markDirty();
}

function updateChartDays(val) {
  const v = parseInt(val);
  ensureCfg().chart_days = [1, 3, 7, 15].includes(v) ? v : 7;
  markDirty();
}

function updateChartOrder(val) {
  const v = parseInt(val);
  ensureCfg().chart_order = Number.isFinite(v) ? v : 0;
  markDirty();
}

function updateCheckInterval(val) {
  ensureCfg().check_interval = normCheckInterval(val);
  markDirty();
}

function updateMaxChangePct(val) {
  const v = parseFloat(val);
  ensureCfg().max_change_percent = Number.isFinite(v) && v >= 0 ? v : 0;
  markDirty();
}

async function testSourceRegex(si) {
  const src = ensureCfg().sources[si];
  const sampleEl = document.getElementById(`regex_sample_${si}`);
  const outEl = document.getElementById(`regex_out_${si}`);
  const text = (sampleEl?.value || '').trim();
  if (!text) {
    outEl.innerHTML = '<span class="text-warning">متن نمونه را وارد کنید</span>';
    return;
  }
  try {
    const d = await (await fetch('/api/parse_value/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text, regex: src.value_regex || '', clean: !!src.clean_text,
        value_formula: src.value_formula || '',
      }),
    })).json();
    const cleanedHtml = d.cleaned != null
      ? `<div class="small text-muted mt-1">پس از پاک‌سازی: <code dir="ltr">${esc(d.cleaned)}</code></div>`
      : '';
    if (d.ok) {
      const formulaNote = (src.value_formula || '').trim() && d.raw_value != null && d.raw_value !== d.value
        ? ` <small class="text-muted">(خام: ${esc(String(d.raw_value))})</small>` : '';
      outEl.innerHTML = `<span class="text-success">✓ مقدار: <b>${d.value}</b>${formulaNote}${d.raw ? ` <small class="text-muted">(${esc(d.raw)})</small>` : ''}</span>${cleanedHtml}`;
    } else {
      outEl.innerHTML = `<span class="text-danger">✗ ${esc(d.msg || 'استخراج ناموفق')}</span>${cleanedHtml}`;
    }
  } catch {
    outEl.innerHTML = '<span class="text-danger">خطای شبکه</span>';
  }
}

function openChartPage() {
  if (!selGroupId || selTopicId === null || selTopicId === undefined) return;
  window.open(`/chart/${encodeURIComponent(selGroupId)}/${selTopicId}`, '_blank');
}

// ─── Backfill: واکشی تاریخچه‌ی یک سورس ───────────────────────
const _bfPollers = {}; // {si: intervalId}

function openBackfill(si) {
  const src = ensureCfg().sources[si];
  if (!src || !(src.chat || '').trim()) {
    showToast('ابتدا chat سورس را وارد کنید', 'warning');
    return;
  }
  document.getElementById('bfModalSrc').textContent = src.chat;
  document.getElementById('bfModalDays').value = '90';
  document.getElementById('bfModalMax').value = '50000';
  document.getElementById('bfModalSi').value = String(si);
  if (window.bootstrap?.Modal) {
    bootstrap.Modal.getOrCreateInstance(document.getElementById('backfillModal')).show();
  }
}

async function startBackfillFromModal() {
  const si = parseInt(document.getElementById('bfModalSi').value);
  const days = Math.max(1, Math.min(180, parseInt(document.getElementById('bfModalDays').value) || 90));
  const maxMsgs = Math.max(100, Math.min(200000, parseInt(document.getElementById('bfModalMax').value) || 50000));
  const src = ensureCfg().sources[si];
  if (!src) return;
  try {
    const r = await fetch('/api/backfill/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        gid: selGroupId, tid: selTopicId, source_chat: src.chat,
        days, max_messages: maxMsgs,
      }),
    });
    const d = await r.json();
    if (!d.ok) { showToast(d.msg || 'خطا', 'danger'); return; }
    if (window.bootstrap?.Modal) {
      bootstrap.Modal.getInstance(document.getElementById('backfillModal'))?.hide();
    }
    showToast('Backfill شروع شد', 'success');
    _renderBfBox(si, { status: 'running', progress: {} });
    _startBfPolling(si, src.chat);
  } catch {
    showToast('خطای شبکه', 'danger');
  }
}

function _bfBoxEl(si) {
  return document.getElementById(`bf_box_${si}`);
}

function _renderBfBox(si, state) {
  const el = _bfBoxEl(si);
  if (!el) return;
  el.classList.remove('d-none');
  const st = state.status || 'idle';
  const p = state.progress || {};
  const stats = state.stats || {};
  const seen = p.seen ?? stats.seen ?? 0;
  const inserted = p.inserted ?? stats.inserted ?? 0;
  const duplicate = p.duplicate ?? stats.duplicate ?? 0;
  const filtered = p.filtered ?? stats.filtered ?? 0;
  const parseFail = p.parse_fail ?? stats.parse_fail ?? 0;
  const oldest = (p.oldest ?? stats.oldest ?? '').slice(0, 19).replace('T', ' ');
  const elapsed = (p.elapsed ?? stats.elapsed ?? 0);
  const fw = (p.floodwait_total ?? stats.floodwait_total ?? 0);
  const maxMsgs = state.max_messages || 50000;
  const pct = Math.min(100, Math.round((seen / maxMsgs) * 100));
  const statusBadge = st === 'running'
    ? '<span class="text-primary"><i class="bi bi-arrow-repeat spin"></i> در حال اجرا</span>'
    : st === 'done'
      ? '<span class="bf-status-done"><i class="bi bi-check-circle"></i> تکمیل شد</span>'
      : st === 'cancelled'
        ? '<span class="bf-status-cancelled"><i class="bi bi-slash-circle"></i> لغو شد</span>'
        : st === 'error'
          ? `<span class="bf-status-error"><i class="bi bi-x-circle"></i> خطا: ${esc(state.error || '')}</span>`
          : '';
  el.innerHTML = `
    <div class="bf-title">
      <i class="bi bi-download"></i> Backfill ${statusBadge}
      ${st === 'running' ? `<button class="btn btn-sm btn-outline-warning ms-auto" onclick="cancelBackfill(${si})">
        <i class="bi bi-stop-fill"></i> لغو</button>` : ''}
    </div>
    <div class="bf-progress"><div style="width:${pct}%"></div></div>
    <div class="bf-stats">
      <div>دیده: <b>${seen.toLocaleString('fa')}</b></div>
      <div>ثبت‌شده: <b class="text-success">${inserted.toLocaleString('fa')}</b></div>
      <div>تکراری: <b>${duplicate.toLocaleString('fa')}</b></div>
      <div>فیلتر: <b>${filtered.toLocaleString('fa')}</b></div>
      <div>parse fail: <b>${parseFail.toLocaleString('fa')}</b></div>
      <div>زمان: <b>${elapsed}s</b></div>
      ${fw ? `<div>FloodWait: <b>${fw}s</b></div>` : ''}
      ${oldest ? `<div>قدیمی‌ترین: <b dir="ltr">${esc(oldest)}</b></div>` : ''}
    </div>`;
}

function _startBfPolling(si, srcChat) {
  if (_bfPollers[si]) clearInterval(_bfPollers[si]);
  _bfPollers[si] = setInterval(async () => {
    try {
      const q = new URLSearchParams({ gid: selGroupId, tid: String(selTopicId), source_chat: srcChat });
      const d = await (await fetch('/api/backfill/status?' + q.toString())).json();
      if (!d.ok || !d.state) return;
      _renderBfBox(si, d.state);
      if (d.state.status !== 'running') {
        clearInterval(_bfPollers[si]);
        delete _bfPollers[si];
        if (d.state.status === 'done') {
          showToast(`Backfill انجام شد — ${(d.state.stats?.inserted || 0).toLocaleString('fa')} نرخ جدید ثبت شد`, 'success');
        }
      }
    } catch { /* network — try again next tick */ }
  }, 2000);
}

async function cancelBackfill(si) {
  const src = ensureCfg().sources[si];
  if (!src) return;
  try {
    await fetch('/api/backfill/cancel', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ gid: selGroupId, tid: selTopicId, source_chat: src.chat }),
    });
  } catch { /* noop */ }
}

// در زمان رندر تاپیک، job های running موجود را restore کن
async function _restoreBackfillStates() {
  try {
    const d = await (await fetch('/api/backfill/status')).json();
    if (!d.ok || !d.jobs) return;
    const cfg = ensureCfg();
    Object.entries(d.jobs).forEach(([k, st]) => {
      const [gid, tid, src] = k.split('|');
      if (gid !== String(selGroupId) || tid !== String(selTopicId)) return;
      const si = (cfg.sources || []).findIndex(s => (s.chat || '').trim() === src);
      if (si < 0) return;
      _renderBfBox(si, st);
      if (st.status === 'running') _startBfPolling(si, src);
    });
  } catch { /* noop */ }
}

async function testChartSend() {
  if (!selGroupId || selTopicId === null || selTopicId === undefined) return;
  const btn = document.getElementById('btnTestChart');
  const out = document.getElementById('chartDiagOut');
  if (btn) { btn.disabled = true; btn.innerHTML = '<i class="bi bi-hourglass-split"></i> در حال ارسال…'; }
  out.innerHTML = '';
  try {
    const r = await fetch(
      `/api/charts/${encodeURIComponent(selGroupId)}/${selTopicId}/test_send`,
      { method: 'POST' }
    );
    const d = await r.json();
    if (d.ok) {
      out.innerHTML = `<span class="text-success">✓ چارت ارسال شد (msg_id=${d.message_id}, ${d.rates_count} نقطه)</span>`;
      showToast('چارت تستی ارسال شد ✓', 'success');
    } else {
      const hint = d.hint ? `<br><code class="small">${esc(d.hint)}</code>` : '';
      out.innerHTML = `<span class="text-danger">✗ ${esc(d.msg || 'خطا')} (${esc(d.stage || '')})</span>${hint}`;
      showToast(d.msg || 'خطا در ارسال چارت', 'danger');
    }
  } catch (e) {
    out.innerHTML = '<span class="text-danger">خطای شبکه</span>';
  }
  if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-send"></i> ارسال چارت آزمایشی'; }
}

async function openPublicShare() {
  const modalEl = document.getElementById('publicShareModal');
  const m = new bootstrap.Modal(modalEl);
  m.show();
  const inp = document.getElementById('publicLinkInput');
  const opn = document.getElementById('publicLinkOpen');
  inp.value = 'در حال آماده‌سازی…';
  try {
    const d = await (await fetch('/api/me/public_token')).json();
    const url = location.origin + d.url;
    inp.value = url;
    opn.href = url;
  } catch {
    inp.value = 'خطا — دوباره تلاش کنید';
  }
  loadBoardInfo();
}

async function loadBoardInfo() {
  const sel = document.getElementById('boardGroupSelect');
  if (!sel) return;
  sel.innerHTML = '';
  (groups || []).filter(g => g.telegram_id).forEach(g => {
    const o = document.createElement('option');
    o.value = g.id;
    o.textContent = g.title || g.id;
    sel.appendChild(o);
  });
  if (!sel.options.length) {
    sel.innerHTML = '<option value="">گروه متصلی وجود ندارد</option>';
  }
  document.getElementById('boardAppUrl').textContent = location.origin + '/board';
  try {
    const d = await (await fetch('/api/board/info')).json();
    const url = location.origin + d.url;
    document.getElementById('boardLinkInput').value = url;
    document.getElementById('boardLinkOpen').href = url;
    document.getElementById('boardMiniAppInput').value = d.miniapp_url || '—';
    document.getElementById('boardBotUser').value = d.custom ? d.bot_username : '';
    document.getElementById('boardAppShort').value = d.app_name || 'board';
    const tokInp = document.getElementById('boardBotToken');
    tokInp.value = '';
    tokInp.placeholder = d.token_hint ? ('ذخیره شده ' + d.token_hint + ' — برای تغییر وارد کنید') : '123456:ABC…';
    document.getElementById('boardBotSummary').textContent =
      '@' + (d.bot_username || '?') + (d.has_token ? ' ✓' : ' — توکن لازم است');
    if (d.custom && !d.has_token) document.getElementById('boardSettingsBox').open = true;
  } catch {
    document.getElementById('boardLinkInput').value = 'خطا';
  }
}

async function sendBoardButton() {
  const sel = document.getElementById('boardGroupSelect');
  const btn = document.getElementById('boardSendBtn');
  if (!sel.value) { showToast('ابتدا یک گروه متصل انتخاب کنید', 'warning'); return; }
  btn.disabled = true;
  try {
    const r = await fetch('/api/groups/' + encodeURIComponent(sel.value) + '/board_button', { method: 'POST' });
    const d = await r.json();
    showToast(d.msg || (d.ok ? 'ارسال شد ✓' : 'خطا'), d.ok ? (d.pinned ? 'success' : 'warning') : 'danger');
  } catch {
    showToast('خطای شبکه', 'danger');
  }
  btn.disabled = false;
}

// ── AI Assistant ───────────────────────────────────────
let assistantMdl = null;

function escHtml(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

async function openAssistant() {
  if (!assistantMdl) assistantMdl = new bootstrap.Modal(document.getElementById('assistantModal'));
  assistantMdl.show();
  await loadAssistant();
}

async function loadAssistant() {
  let d;
  try { d = await (await fetch('/api/assistant/settings')).json(); }
  catch { showToast('خطا در بارگذاری تنظیمات دستیار', 'danger'); return; }
  document.getElementById('asBot').textContent = d.bot_username ? '@' + d.bot_username : '—';
  document.getElementById('asEnabled').checked = !!d.enabled;
  document.getElementById('asModel').value = d.model || '';
  document.getElementById('asLimit').value = d.daily_limit ?? 20;
  document.getElementById('asAlertLimit').value = d.alert_limit ?? 5;
  const wk = d.weekly || {};
  document.getElementById('asWeekly').checked = !!wk.enabled;
  document.getElementById('asWeekday').value = String(wk.weekday ?? 4);
  document.getElementById('asWeeklyTime').value = wk.time || '10:00';
  const alerts = d.alerts || [];
  document.getElementById('asAlerts').innerHTML = alerts.length ? alerts.map(a =>
    `<div class="border-bottom py-1">${a.active ? '🟢' : (a.fired_at ? '🔔' : '⚪')}
      <b>${escHtml(a.tg_user_name || '')}</b>: ${escHtml(a.topic_label)} ${a.op === 'above' ? '≥' : '≤'}
      <span dir="ltr">${Number(a.target).toLocaleString('en-US')}</span>
      <span class="text-muted">${a.fired_at ? '· فعال شد ' + escHtml(a.fired_at.slice(5, 16)) + ' (' + Number(a.fired_value).toLocaleString('en-US') + ')' : (a.active ? '· در انتظار' : '· حذف شده')}</span></div>`).join('')
    : 'هنوز هشداری ساخته نشده. اعضا در گروه می‌نویسند: «/ask وقتی دلار از ۳۰۰ هزار رد شد خبرم کن»';
  const key = document.getElementById('asKey');
  key.value = '';
  key.placeholder = d.has_key ? ('ذخیره شده ' + d.key_hint + ' — برای تغییر وارد کنید') : 'AIza…';

  const linked = (groups || []).filter(g => g.telegram_id);
  const box = document.getElementById('asGroups');
  box.innerHTML = linked.length ? '' : '<span class="text-muted small">گروه متصلی وجود ندارد</span>';
  const tsel = document.getElementById('asTestGroup');
  tsel.innerHTML = '';
  linked.forEach(g => {
    const id = 'asg_' + g.id;
    box.insertAdjacentHTML('beforeend',
      `<div class="form-check m-0"><input class="form-check-input as-group" type="checkbox" id="${id}" value="${escHtml(g.id)}"
        ${(d.groups || []).includes(g.id) ? 'checked' : ''}><label class="form-check-label small" for="${id}">${escHtml(g.title || g.id)}</label></div>`);
    tsel.insertAdjacentHTML('beforeend', `<option value="${escHtml(g.id)}">${escHtml(g.title || g.id)}</option>`);
  });

  const st = d.status || {};
  const badge = document.getElementById('asStatus');
  const map = { running: ['bg-success', 'در حال اجرا'], starting: ['bg-info', 'در حال شروع'],
                error: ['bg-danger', 'خطا'], stopped: ['bg-secondary', 'متوقف'] };
  const [cls, txt] = map[st.state] || map.stopped;
  badge.className = 'badge ' + cls;
  badge.textContent = txt;
  badge.title = st.error || '';
  if (!d.has_bot_token) {
    badge.className = 'badge bg-warning text-dark';
    badge.textContent = 'توکن ربات تنظیم نشده';
    badge.title = 'در «اشتراک عمومی» ← ربات Mini App توکن ربات را وارد کنید';
  }
  if (st.state === 'error' && st.error) badge.textContent = 'خطا: ' + st.error.slice(0, 60);

  const logs = d.logs || [];
  document.getElementById('asLogs').innerHTML = logs.length ? logs.map(l =>
    `<div class="border-bottom py-1"><span dir="ltr">${escHtml(l.ts.slice(5, 16))}</span> ·
      <b>${escHtml(l.user || '')}</b>: ${escHtml(l.q || '')}
      <span class="text-muted">${l.kind === 'ask' ? `(${escHtml(l.intent || '?')}${l.llm ? ' · AI' : ''} · ${l.ms || 0}ms)` : '(' + escHtml(l.kind) + ')'}</span>
      ${l.error ? `<span class="text-danger">⚠ ${escHtml(l.error)}</span>` : ''}</div>`).join('')
    : 'هنوز سؤالی پرسیده نشده.';
}

async function saveAssistant() {
  const btn = document.getElementById('asSaveBtn');
  btn.disabled = true;
  const body = {
    enabled: document.getElementById('asEnabled').checked,
    groups: [...document.querySelectorAll('.as-group:checked')].map(x => x.value),
    gemini_key: document.getElementById('asKey').value.trim(),
    model: document.getElementById('asModel').value.trim(),
    daily_limit: parseInt(document.getElementById('asLimit').value || '0', 10),
    alert_limit: parseInt(document.getElementById('asAlertLimit').value || '5', 10),
    weekly: {
      enabled: document.getElementById('asWeekly').checked,
      weekday: parseInt(document.getElementById('asWeekday').value, 10),
      time: document.getElementById('asWeeklyTime').value || '10:00',
    },
  };
  try {
    const d = await (await fetch('/api/assistant/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })).json();
    if (!d.ok) showToast(d.msg || 'خطا', 'danger');
    else { showToast('تنظیمات دستیار ذخیره شد ✓', 'success'); setTimeout(loadAssistant, 2500); }
  } catch { showToast('خطای شبکه', 'danger'); }
  btn.disabled = false;
}

async function testAssistant() {
  const q = document.getElementById('asTestQ').value.trim();
  const gid = document.getElementById('asTestGroup').value;
  const out = document.getElementById('asTestOut');
  const btn = document.getElementById('asTestBtn');
  if (!q || !gid) return;
  btn.disabled = true;
  out.style.display = '';
  out.textContent = '⏳ در حال بررسی…';
  try {
    const d = await (await fetch('/api/assistant/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ question: q, group_id: gid }),
    })).json();
    if (!d.ok) { out.textContent = d.msg || 'خطا'; }
    else {
      out.innerHTML = (d.chart ? `<img src="${d.chart}" style="width:100%;border-radius:8px;margin-bottom:8px">` : '') +
        d.html.replace(/\n/g, '<br>') +
        `<div class="text-muted mt-2" dir="ltr" style="font-size:11px">${escHtml(JSON.stringify(d.plan))} · ${d.used_llm ? 'AI' : 'no-AI'} · ${d.ms}ms${d.error ? ' · ⚠ ' + escHtml(d.error) : ''}</div>`;
    }
  } catch { out.textContent = 'خطای شبکه'; }
  btn.disabled = false;
}

async function testWeekly() {
  const gid = document.getElementById('asTestGroup').value;
  if (!gid) { showToast('ابتدا یک گروه انتخاب کنید', 'warning'); return; }
  const btn = document.getElementById('asWeeklyTestBtn');
  btn.disabled = true;
  try {
    const d = await (await fetch('/api/assistant/weekly_test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ group_id: gid }),
    })).json();
    showToast(d.msg || (d.ok ? 'ارسال شد' : 'خطا'), d.ok ? 'success' : 'danger');
    if (d.ok) setTimeout(loadAssistant, 15000);
  } catch { showToast('خطای شبکه', 'danger'); }
  btn.disabled = false;
}

async function saveBoardSettings() {
  const body = {
    bot_username: document.getElementById('boardBotUser').value.trim(),
    app_name: document.getElementById('boardAppShort').value.trim(),
    bot_token: document.getElementById('boardBotToken').value.trim(),
  };
  try {
    const r = await fetch('/api/board/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!d.ok) { showToast(d.msg || 'خطا', 'danger'); return; }
    showToast('تنظیمات ربات تابلو ذخیره شد ✓', 'success');
    loadBoardInfo();
  } catch {
    showToast('خطای شبکه', 'danger');
  }
}

function copyInput(id) {
  const inp = document.getElementById(id);
  try { navigator.clipboard.writeText(inp.value); }
  catch { inp.select(); document.execCommand('copy'); }
  showToast('کپی شد ✓', 'success');
}

async function rotatePublicLink() {
  if (!confirm('با ساخت لینک جدید، لینک قبلی نامعتبر می‌شود. ادامه؟')) return;
  try {
    const d = await (await fetch('/api/me/public_token/rotate', { method: 'POST' })).json();
    const url = location.origin + d.url;
    document.getElementById('publicLinkInput').value = url;
    document.getElementById('publicLinkOpen').href = url;
    showToast('لینک جدید ساخته شد ✓', 'success');
    loadBoardInfo();
  } catch {
    showToast('خطا در ساخت لینک', 'danger');
  }
}

function copyPublicLink() {
  const inp = document.getElementById('publicLinkInput');
  inp.select();
  inp.setSelectionRange(0, 99999);
  try {
    navigator.clipboard.writeText(inp.value);
    showToast('کپی شد ✓', 'success');
  } catch {
    document.execCommand('copy');
    showToast('کپی شد ✓', 'success');
  }
}

async function checkChartStatus(retry = true) {
  const out = document.getElementById('chartDiagOut');
  out.innerHTML = '<span class="text-muted">در حال بررسی…</span>';
  try {
    const url = '/api/charts/status' + (retry ? '?retry=1' : '');
    const d = await (await fetch(url)).json();
    if (d.matplotlib_available) {
      out.innerHTML = '<span class="text-success">✓ matplotlib در دسترس است</span>';
    } else {
      const err = d.error || 'خطای نامشخص (احتمالاً سرویس restart نشده)';
      out.innerHTML = `<span class="text-danger">✗ matplotlib در دسترس نیست</span>
        <br><small class="text-muted">${esc(err)}</small>
        <br><code class="small">${esc(d.install_hint || '')}</code>`;
    }
  } catch {
    out.innerHTML = '<span class="text-danger">خطای شبکه</span>';
  }
}

function deleteSource(si) {
  ensureCfg().sources.splice(si, 1);
  renderTopicDetail();
  markDirty();
}

function updateChat(si, val) {
  ensureCfg().sources[si].chat = val;
  markDirty();
}

function addFilterRule(si) {
  ensureCfg().sources[si].filters.push([]);
  renderTopicDetail();
  markDirty();
}

function deleteFilterRule(si, ri) {
  ensureCfg().sources[si].filters.splice(ri, 1);
  renderTopicDetail();
  markDirty();
}

function onPhraseKey(e, si, ri) {
  if (e.key !== 'Enter') return;
  const phrase = e.target.value.trim();
  if (!phrase) return;
  ensureCfg().sources[si].filters[ri].push(phrase);
  e.target.value = '';
  renderTopicDetail();
  markDirty();
}

function deletePhrase(si, ri, pi) {
  const rule = ensureCfg().sources[si].filters[ri];
  rule.splice(pi, 1);
  if (rule.length === 0) ensureCfg().sources[si].filters.splice(ri, 1);
  renderTopicDetail();
  markDirty();
}

function renderFilterRules(si, filters) {
  if (!filters.length) {
    return `<div class="filter-rules-wrap"><span class="all-badge">همه پیام‌ها فوروارد می‌شوند</span>
      <button class="btn-add-rule ms-2" onclick="addFilterRule(${si})">+ فیلتر</button></div>`;
  }
  const rulesHtml = filters.map((rule, ri) => {
    const phrasesWithAnd = rule.map((phrase, pi) =>
      (pi > 0 ? '<span class="rule-and-badge">و</span>' : '') +
      `<span class="filter-tag">${esc(phrase)}<button onclick="deletePhrase(${si},${ri},${pi})"><i class="bi bi-x"></i></button></span>`
    ).join('');
    return `${ri > 0 ? '<div class="rule-row"><span class="rule-or-badge">── یا ──</span></div>' : ''}
      <div class="rule-row">${phrasesWithAnd}
        <input class="filter-input" placeholder="عبارت… Enter" onkeydown="onPhraseKey(event,${si},${ri})">
        <button class="btn-del-rule" onclick="deleteFilterRule(${si},${ri})"><i class="bi bi-trash3"></i></button></div>`;
  }).join('');
  return `<div class="filter-rules-wrap">${rulesHtml}
    <button class="btn-add-rule" onclick="addFilterRule(${si})">+ قانون (یا)</button></div>`;
}

function renderTopicDetail() {
  hideMainPanels();
  const detail = document.getElementById('topicDetail');
  // tid === 0 برای «چت اصلی» در گروه‌های non-forum معتبر است؛ پس null/undefined را چک می‌کنیم
  if (!selGroupId || selTopicId === null || selTopicId === undefined) {
    if (selGroupId) loadGroupDashboard(selGroupId);
    else loadDashboard();
    return;
  }
  detail.style.display = 'block';
  const g = groups.find(x => x.id === selGroupId);
  const topics = tgTopicsByGroup[selGroupId] || [];
  const tgt = topics.find(t => t.id === selTopicId);
  const isMainChat = (selTopicId === 0 && !groupIsForum(g));
  const title = tgt ? tgt.title : (isMainChat ? 'چت اصلی' : `Topic ${selTopicId}`);
  const headerSub = isMainChat ? 'چت اصلی' : `Topic ${selTopicId}`;
  const headerIcon = isMainChat ? 'bi-chat-dots' : 'bi-hash';
  const cfg = ensureCfg();
  const sources = cfg.sources;
  const chartOn = !!cfg.chart_enabled;
  const forwardOn = cfg.forward_enabled !== false;
  const chartMsgOn = cfg.chart_message_enabled !== false;
  const publicChartOn = cfg.public_chart_enabled !== false && chartOn;
  const forumRateOn = !!cfg.forum_rate_enabled;
  const showForumRate = groupIsForum(g);

  detail.innerHTML = `
    <div class="topic-hdr">
      <div class="topic-hdr-icon"><i class="bi ${headerIcon}"></i></div>
      <div>
        <div class="topic-hdr-title">${esc(title)}</div>
        <div class="topic-hdr-id">${esc(g?.title || '')} · ${headerSub}</div>
      </div>
      <button class="btn btn-sm btn-outline-secondary me-0 ms-auto" onclick="selectGroup('${selGroupId}')">
        <i class="bi bi-people me-1"></i>پروفایل گروه</button>
    </div>

    <div class="interval-box">
      <i class="bi bi-stopwatch"></i>
      <label for="checkInterval" class="fw-bold">زمان‌بندی پردازش:</label>
      <select id="checkInterval" class="form-select form-select-sm" onchange="updateCheckInterval(this.value)">
        ${CHECK_INTERVALS.map(m => `<option value="${m}" ${cfg.check_interval === m ? 'selected' : ''}>${intervalLabel(m)}</option>`).join('')}
      </select>
      <div class="form-text">
        در حالت زمان‌بندی‌شده، پیام‌ها تک‌به‌تک پردازش نمی‌شوند؛ در هر بازه فقط آخرین پیامِ منطبقِ هر سورس
        بررسی می‌شود (فوروارد، ثبت نرخ و یک چارت). برای سورس‌های پرتکرار مناسب است و از صف و محدودیت تلگرام جلوگیری می‌کند.
      </div>
    </div>

    <div class="chart-section">
      <div class="chart-toggle">
        <label class="form-check form-switch m-0">
          <input class="form-check-input" type="checkbox" id="chartEnabled" ${chartOn ? 'checked' : ''}
                 onchange="toggleChartEnabled(this.checked)">
          <span class="form-check-label fw-bold">
            <i class="bi bi-graph-up-arrow text-primary me-1"></i> استخراج و ثبت نرخ این تاپیک
          </span>
        </label>
        ${chartOn ? `<button class="btn btn-sm btn-outline-primary" onclick="openChartPage()">
          <i class="bi bi-bar-chart-line me-1"></i>نمایش نمودار</button>` : ''}
      </div>
      ${chartOn ? `
        <div class="chart-fields">
          <div class="row g-2 mb-3">
            <div class="${showForumRate ? 'col-md-3' : 'col-md-4'}">
              <label class="form-check form-switch m-0">
                <input class="form-check-input" type="checkbox" ${forwardOn ? 'checked' : ''}
                       onchange="toggleForwardEnabled(this.checked)">
                <span class="form-check-label small">
                  <i class="bi bi-send text-primary me-1"></i> فوروارد پیام به گروه
                </span>
              </label>
            </div>
            <div class="${showForumRate ? 'col-md-3' : 'col-md-4'}">
              <label class="form-check form-switch m-0">
                <input class="form-check-input" type="checkbox" ${chartMsgOn ? 'checked' : ''}
                       onchange="toggleChartMessageEnabled(this.checked)">
                <span class="form-check-label small">
                  <i class="bi bi-image text-success me-1"></i> ارسال تصویر نمودار به گروه
                </span>
              </label>
            </div>
            <div class="${showForumRate ? 'col-md-3' : 'col-md-4'}">
              <label class="form-check form-switch m-0">
                <input class="form-check-input" type="checkbox" ${publicChartOn ? 'checked' : ''}
                       onchange="togglePublicChartEnabled(this.checked)">
                <span class="form-check-label small">
                  <i class="bi bi-globe2 text-info me-1"></i> نمایش در صفحه عمومی
                </span>
              </label>
            </div>
            ${showForumRate ? `
              <div class="col-md-3">
                <label class="form-check form-switch m-0" title="آپدیت یک پیام ثابت در تاپیک General گروه">
                  <input class="form-check-input" type="checkbox" ${forumRateOn ? 'checked' : ''}
                         onchange="toggleForumRateEnabled(this.checked)">
                  <span class="form-check-label small">
                    <i class="bi bi-chat-square-text text-warning me-1"></i> آپدیت نرخ در تالار
                  </span>
                </label>
              </div>
            ` : ''}
          </div>

          <label class="small text-muted mb-1">برچسب نمودار (نام واحد یا نرخ)</label>
          <input class="form-control form-control-sm" value="${esc(cfg.chart_label || '')}"
                 oninput="updateChartLabel(this.value)" placeholder="مثلاً: دلار به افغانی">

          <div class="d-flex align-items-center gap-2 mt-2">
            <label class="small text-muted mb-0" style="white-space:nowrap">
              <i class="bi bi-calendar3 text-primary me-1"></i>بازهٔ نمودار ارسالی:
            </label>
            <div class="btn-group btn-group-sm" role="group">
              ${[1, 3, 7, 15].map(d => `
                <input type="radio" class="btn-check" name="chartDays" id="chartDays${d}"
                       ${cfg.chart_days === d ? 'checked' : ''}
                       onchange="updateChartDays(${d})">
                <label class="btn btn-outline-primary" for="chartDays${d}">${d} روز</label>
              `).join('')}
            </div>
          </div>

          <label class="form-check form-switch mt-2 mb-0">
            <input class="form-check-input" type="checkbox" id="skipUnchanged"
                   ${cfg.skip_unchanged !== false ? 'checked' : ''}
                   onchange="toggleSkipUnchanged(this.checked)">
            <span class="form-check-label small">
              <i class="bi bi-funnel text-warning me-1"></i>
              نادیده گرفتن مقادیر تکراری (اگر عدد با آخرین مقدار یکسان بود، ثبت/فوروارد/چارت انجام نشود)
            </span>
          </label>

          <div class="row g-2 mt-2 align-items-end">
            <div class="col-6">
              <label class="small text-muted mb-1">
                <i class="bi bi-shield-check text-success me-1"></i>
                حداکثر تغییر مجاز (٪)
              </label>
              <div class="input-group input-group-sm">
                <input type="number" class="form-control" min="0" max="100" step="0.5"
                       value="${cfg.max_change_percent ?? 10}"
                       oninput="updateMaxChangePct(this.value)">
                <span class="input-group-text">%</span>
              </div>
              <div class="form-text small">
                عدد بیش از این حد نسبت به آخرین مقدار → کامل نادیده (۰ = غیرفعال)
              </div>
            </div>
            <div class="col-6">
              <label class="small text-muted mb-1">
                <i class="bi bi-sort-numeric-down text-primary me-1"></i>
                اولویت در صفحهٔ عمومی
              </label>
              <input type="number" class="form-control form-control-sm" step="1"
                     value="${cfg.chart_order ?? 0}"
                     oninput="updateChartOrder(this.value)">
              <div class="form-text small">عدد کوچک‌تر = بالاتر در لیست</div>
            </div>
          </div>

          <div class="form-text small">
            <i class="bi bi-info-circle"></i>
            عبارت regex برای استخراج مقدار را در هر سورس جدا تنظیم کنید (پیام هر سورس فرمت خود را دارد).
          </div>
          <div class="d-flex gap-2 mt-2 flex-wrap align-items-center">
            <button class="btn btn-sm btn-outline-secondary" onclick="checkChartStatus()">
              <i class="bi bi-shield-check"></i> بررسی وضعیت چارت
            </button>
            <button class="btn btn-sm btn-outline-primary" id="btnTestChart" onclick="testChartSend()">
              <i class="bi bi-send"></i> ارسال چارت آزمایشی
            </button>
            <span id="chartDiagOut" class="small flex-grow-1"></span>
          </div>
        </div>` : ''}
    </div>

    <div class="sec-head">
      <h6><i class="bi bi-broadcast-pin"></i> سورس‌ها</h6>
      <div class="d-flex gap-1">
        <button class="btn btn-sm btn-outline-primary" onclick="addSource()"><i class="bi bi-plus-lg me-1"></i>سورس</button>
        <button class="btn btn-sm btn-outline-success" onclick="addApiSource()"><i class="bi bi-plug me-1"></i>سورس API</button>
      </div>
    </div>
    ${sources.length ? sources.map((src, si) => {
      const isEnabled = src.enabled !== false;
      if (src.type === 'api') return renderApiSourceCard(src, si, isEnabled, cfg);
      return `
      <div class="source-card ${isEnabled ? '' : 'disabled'}">
        <div class="src-top">
          <label class="src-toggle form-check form-switch m-0" title="${isEnabled ? 'فعال — کلیک برای غیرفعال‌سازی' : 'غیرفعال — کلیک برای فعال‌سازی'}">
            <input class="form-check-input" type="checkbox" ${isEnabled ? 'checked' : ''}
                   onchange="toggleSourceEnabled(${si}, this.checked)">
          </label>
          <i class="bi bi-telegram"></i>
          <input type="text" dir="ltr" value="${esc(src.chat || '')}" onchange="updateChat(${si},this.value)" placeholder="@channel">
          <button class="src-del" onclick="deleteSource(${si})"><i class="bi bi-x-circle-fill"></i></button>
        </div>
        ${renderFilterRules(si, src.filters || [])}
        ${chartOn ? `
          <div class="src-regex">
            <label class="small text-muted mb-1">
              <i class="bi bi-regex me-1"></i> Regex استخراج عدد (این سورس):
            </label>
            <input class="form-control form-control-sm" dir="ltr"
                   value="${esc(src.value_regex || '')}"
                   oninput="updateSourceRegex(${si}, this.value)"
                   placeholder="مثلاً: ([\\d,\\.]+)">
            <div class="form-check form-switch mt-2" title="حذف ایموجی، علائم دکوراتیو و کاراکترهای نامرئی قبل از regex">
              <input class="form-check-input" type="checkbox" id="src_clean_${si}"
                     ${src.clean_text ? 'checked' : ''}
                     onchange="toggleSourceCleanText(${si}, this.checked)">
              <label class="form-check-label small" for="src_clean_${si}">
                <i class="bi bi-magic me-1"></i> پاک‌سازی متن پیش از استخراج
                <span class="text-muted">(حذف ایموجی/کاراکترهای دکوراتیو)</span>
              </label>
            </div>
            ${renderValueFormulaField(src, si)}
            <div class="regex-test mt-2">
              <textarea id="regex_sample_${si}" class="form-control form-control-sm" rows="2"
                        placeholder="یک نمونه پیام از این سورس را اینجا بچسبانید برای تست…"></textarea>
              <div class="d-flex align-items-center gap-2 mt-1">
                <button class="btn btn-sm btn-outline-secondary" onclick="testSourceRegex(${si})">
                  <i class="bi bi-play-fill"></i> تست
                </button>
                <span id="regex_out_${si}" class="small"></span>
              </div>
            </div>
            <div class="d-flex justify-content-between align-items-center mt-2">
              <small class="text-muted">
                <i class="bi bi-clock-history me-1"></i>
                بازیابی تاریخچه از این سورس (تا ۳ ماه گذشته):
              </small>
              <button class="btn btn-sm btn-outline-info" onclick="openBackfill(${si})">
                <i class="bi bi-download me-1"></i> بازیابی تاریخچه
              </button>
            </div>
            <div id="bf_box_${si}" class="bf-box d-none"></div>
          </div>` : ''}
      </div>`;
    }).join('')
      : '<div class="no-sources"><i class="bi bi-inbox"></i>سورسی نیست</div>'}
    <button class="btn-add-src mt-2" onclick="addSource()"><i class="bi bi-plus-circle"></i> سورس جدید</button>
    <p class="text-warning mt-3 mb-0" style="font-size:.78rem"><i class="bi bi-exclamation-triangle me-1"></i>
      پس از تغییرات حتماً <strong>ذخیره تغییرات</strong> را بزنید تا فوروارد و نمودار به‌روز شوند.</p>`;
  // پس از رندر، job های در حال اجرا را restore کن (تا اگر کاربر صفحه را عوض کرد و برگشت، progress ادامه پیدا کند)
  setTimeout(() => { try { _restoreBackfillStates(); } catch {} }, 50);
}

function goHome() {
  selGroupId = null;
  selTopicId = null;
  loadDashboard();
}

async function deleteGroupFromList(gid) {
  if (!confirm('این گروه فقط از لیست TeleFilter حذف می‌شود.\nدر تلگرام باقی می‌ماند. ادامه؟')) return;
  try {
    const d = await (await fetch(`/api/groups/${encodeURIComponent(gid)}`, { method: 'DELETE' })).json();
    if (d.ok) {
      await loadConfigFromServer();
      delete tgTopicsByGroup[gid];
      goHome();
      showToast('از لیست حذف شد ✓', 'success');
    } else showToast('خطا در حذف', 'danger');
  } catch { showToast('خطای شبکه', 'danger'); }
}

async function inviteGroupMember(gid) {
  const inp = document.getElementById('inviteMemberInput');
  const user = inp?.value?.trim();
  if (!user) { showToast('username یا ID وارد کنید', 'warning'); return; }
  try {
    const d = await (await fetch(`/api/groups/${encodeURIComponent(gid)}/members`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user }),
    })).json();
    if (d.ok) {
      showToast(d.msg || 'دعوت ارسال شد ✓', 'success');
      if (inp) inp.value = '';
      loadGroupDashboard(gid);
    } else showToast(d.msg || 'خطا', 'danger');
  } catch { showToast('خطای شبکه', 'danger'); }
}

async function removeGroupMember(gid, memberId) {
  if (!confirm('این کاربر از گروه حذف شود؟')) return;
  try {
    const d = await (await fetch(`/api/groups/${encodeURIComponent(gid)}/members/${memberId}`, {
      method: 'DELETE',
    })).json();
    if (d.ok) {
      showToast('عضو حذف شد ✓', 'success');
      loadGroupDashboard(gid);
    } else showToast(d.msg || 'خطا', 'danger');
  } catch { showToast('خطای شبکه', 'danger'); }
}

async function saveAll() {
  const buildTopic = (topic_id, name, data) => ({
    topic_id,
    name,
    chart_enabled: !!data.chart_enabled,
    forward_enabled: data.forward_enabled !== false,
    chart_message_enabled: data.chart_message_enabled !== false,
    public_chart_enabled: !!data.chart_enabled && data.public_chart_enabled !== false,
    forum_rate_enabled: !!data.chart_enabled && !!data.forum_rate_enabled,
    chart_label: data.chart_label || '',
    skip_unchanged: data.skip_unchanged !== false,
    chart_days: [1, 3, 7, 15].includes(parseInt(data.chart_days)) ? parseInt(data.chart_days) : 7,
    chart_order: Number.isFinite(parseInt(data.chart_order)) ? parseInt(data.chart_order) : 0,
    check_interval: normCheckInterval(data.check_interval),
    max_change_percent: Number.isFinite(parseFloat(data.max_change_percent)) ? parseFloat(data.max_change_percent) : 10,
    sources: (data.sources || []).map(serializeSource),
  });
  const outGroups = groups.map(g => {
    const topics = [];
    let tlist = tgTopicsByGroup[g.id] || [];
    if (!tlist.length && !groupIsForum(g)) {
      tlist = [{ id: 0, title: 'چت اصلی' }];
    }
    for (const t of tlist) {
      const data = cfgMap[cfgKey(g.id, t.id)];
      if (data?.sources?.length) {
        topics.push(buildTopic(t.id, t.title, data));
      }
    }
    for (const [k, data] of Object.entries(cfgMap)) {
      if (!k.startsWith(g.id + ':') || !data.sources?.length) continue;
      const tid = parseInt(k.split(':')[1], 10);
      if (topics.some(x => x.topic_id === tid)) continue;
      topics.push(buildTopic(tid, '', data));
    }
    const row = { id: g.id, title: g.title, telegram_id: g.telegram_id, origin: g.origin, topics };
    if (g.is_forum !== undefined) row.is_forum = g.is_forum;
    return row;
  });
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ groups: outGroups }),
  });
  await res.json();
  await loadConfigFromServer();
  markClean();
  showToast('ذخیره شد ✓ — فوروارد در حال به‌روزرسانی', 'success');
  await refreshStatus();
}

async function refreshForwarder() {
  const dirty = document.getElementById('saveBtn').classList.contains('dirty');
  if (dirty && !confirm('تغییرات ذخیره‌نشده دارید — ریفرش با تنظیمات ذخیره‌شده انجام می‌شود. ادامه؟')) return;
  const btn = document.getElementById('refreshFwdBtn');
  btn.disabled = true;
  btn.innerHTML = '<i class="bi bi-arrow-repeat spin"></i> در حال ریفرش…';
  try {
    const d = await (await fetch('/api/forwarder/refresh', { method: 'POST' })).json();
    if (d.ok) {
      showToast(`فورواردر ری‌استارت شد — ${d.dropped || 0} مورد از صف حذف شد؛ آخرین پیام‌ها در حال پردازش`, 'success');
    } else {
      showToast(d.msg || 'خطا در ریفرش فورواردر', 'danger');
    }
  } catch {
    showToast('خطای شبکه', 'danger');
  }
  btn.disabled = false;
  btn.innerHTML = '<i class="bi bi-arrow-repeat"></i> ریفرش فورواردر';
  await refreshStatus();
}

function normalizeFilters(filters) {
  if (!filters?.length) return [];
  if (typeof filters[0] === 'string') return filters.map(f => [f]);
  return filters;
}

function markDirty() {
  const b = document.getElementById('saveBtn');
  b.className = 'btn-save dirty';
  b.innerHTML = '<i class="bi bi-floppy-fill"></i> ذخیره *';
}

function markClean() {
  const b = document.getElementById('saveBtn');
  b.className = 'btn-save';
  b.innerHTML = '<i class="bi bi-floppy-fill"></i> ذخیره تغییرات';
}

function showToast(msg, type = 'success') {
  const b = document.getElementById('toastBox');
  b.style.background = { success: '#16a34a', danger: '#dc2626', warning: '#d97706' }[type] || '#1e40af';
  b.textContent = msg;
  b.style.display = 'block';
  setTimeout(() => b.style.display = 'none', 3000);
}

function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function toggleUserMenu() {
  const m = document.getElementById('userMenu');
  m.style.display = m.style.display === 'none' ? 'block' : 'none';
}

async function openAdmin() {
  adminMdl.show();
  await loadAdminUsers();
}

async function loadAdminUsers() {
  const body = document.getElementById('adminBody');
  body.innerHTML = '<div class="text-center text-muted py-3"><i class="bi bi-hourglass-split spin"></i></div>';
  try {
    const d = await (await fetch('/api/admin/users')).json();
    if (!d.users?.length) { body.innerHTML = '<p class="text-muted text-center">کاربری نیست</p>'; return; }
    body.innerHTML = d.users.map(u => `
      <div class="admin-user-row">
        <div class="admin-user-info">
          <div class="admin-user-name">${esc(u.first_name)} ${u.is_admin ? '<span class="badge bg-primary">ادمین</span>' : ''}</div>
          <div class="admin-user-meta">@${esc(u.username || '—')} · Bot: ${u.bot_status}</div>
        </div>
        <div>${!u.is_approved ? `<button class="btn btn-sm btn-success" onclick="adminApprove(${u.tg_id},false)">تأیید</button>` :
          `<button class="btn btn-sm btn-outline-danger" onclick="adminRevoke(${u.tg_id})">لغو</button>`}</div>
      </div>`).join('');
  } catch { body.innerHTML = '<p class="text-danger">خطا</p>'; }
}

async function adminApprove(uid, asAdmin) {
  await fetch(`/api/admin/users/${uid}/approve`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ admin: asAdmin }),
  });
  showToast('تأیید شد', 'success');
  loadAdminUsers();
}

async function adminRevoke(uid) {
  if (!confirm('لغو دسترسی؟')) return;
  await fetch(`/api/admin/users/${uid}/revoke`, { method: 'POST' });
  loadAdminUsers();
}

async function bootMain() {
  await refreshStatus();
  renderTree();
  await loadDashboard();
  markClean();
  if (!needsTelethon && groups.length) {
    if (groups.length === 1) expandedGroups.add(groups[0].id);
    await syncAllTopics();
    renderTree();
  }
  startStatusPolling();
}
