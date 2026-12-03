"""دستیار نرخ ربات تلگرام (Bot API، long-polling داخل پروسه‌ی پنل).

- سؤال هوشمند: منشن ربات، ریپلای به پیام ربات، /ask یا گزینه‌ی «بپرس از دستیار» در inline
  → LLM سؤال را به plan تبدیل می‌کند، rate_query اعداد را حساب می‌کند،
    LLM یک پاراگراف تحلیل می‌نویسد. اگر LLM در دسترس نباشد، plan تقریبی + فقط اعداد.
- چارت روی درخواست و تحلیل نسبت به هم (correlate) با تصویر ApexCharts.
- هشدار قیمت (پیام خصوصی، یک‌بار مصرف) + /alerts برای لیست و حذف.
- گزارش هفتگی در تالار.
- inline سریع (@bot دلار): کارت آخرین نرخ‌ها بدون LLM.

panel یک registry می‌دهد: لیست entryها برای هر کاربر با دستیار فعال:
  {uid, bot_token, bot_username, settings, groups}
"""
from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import assistant_store as store
import llm_client
import rate_query as rq

logger = logging.getLogger('telefilter.assistant')

_registry = None            # callable → list[entry]
_run_coro = None            # callable(coro, timeout) → result  (event loop تلگرام؛ برای Playwright)
_pollers: dict[str, '_Poller'] = {}
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='assist')
_lock = threading.Lock()
_logs: dict[int, deque] = {}
_usage: dict[tuple, int] = {}          # (uid, user_id, yyyy-mm-dd) → count
_last_ask: dict[tuple, float] = {}     # (uid, user_id) → ts
_cache: dict[tuple, tuple] = {}        # (chat_id, question) → (ts, html)
CACHE_TTL = 300
COOLDOWN = 4
ASK_PREFIX = '❓ '
CAPTION_MAX = 1024
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(rq.DB_PATH)), 'assistant_state.json')

if not logger.handlers:
    _h = logging.StreamHandler()          # → journalctl
    _h.setFormatter(logging.Formatter('[assistant] %(levelname)s %(message)s'))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False


# ── Bot API ────────────────────────────────────────────────
def bot_api(token: str, method: str, payload: dict | None = None, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        f'https://api.telegram.org/bot{token}/{method}',
        data=json.dumps(payload or {}).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode('utf-8'))
        except Exception:
            return {'ok': False, 'error_code': e.code, 'description': f'HTTP {e.code}'}
    except Exception as e:
        return {'ok': False, 'description': str(e)}


def bot_send_photo(token: str, chat_id, png: bytes, caption: str = '', extra: dict | None = None) -> dict:
    """sendPhoto با multipart/form-data (بدون وابستگی خارجی)."""
    boundary = uuid.uuid4().hex
    fields = {'chat_id': str(chat_id), 'caption': caption, 'parse_mode': 'HTML'}
    for k, v in (extra or {}).items():
        fields[k] = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
    body = bytearray()
    for k, v in fields.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n').encode()
        body += str(v).encode('utf-8') + b'\r\n'
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
             'Content-Type: image/png\r\n\r\n').encode()
    body += png + b'\r\n' + f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendPhoto', data=bytes(body),
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode('utf-8'))
        except Exception:
            return {'ok': False, 'description': f'HTTP {e.code}'}
    except Exception as e:
        return {'ok': False, 'description': str(e)}


def log_event(uid: int, kind: str, **kw):
    d = _logs.setdefault(uid, deque(maxlen=200))
    d.appendleft({'ts': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'), 'kind': kind, **kw})


def get_logs(uid: int, n: int = 40) -> list[dict]:
    return list(_logs.get(uid, []))[:n]


def status_for(token: str) -> dict:
    p = _pollers.get(token)
    if not p:
        return {'state': 'stopped'}
    return {'state': p.state, 'error': p.error, 'last_update': p.last_update}


# ── Quota (مشترک بین گروه و Mini App) ─────────────────────────
def consume_quota(uid: int, user_id: int, settings: dict) -> tuple[bool, str]:
    now = time.time()
    if now - _last_ask.get((uid, user_id), 0) < COOLDOWN:
        return False, 'cooldown'
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    limit = int(settings.get('daily_limit') or 0)
    used = _usage.get((uid, user_id, day), 0)
    if limit and used >= limit:
        return False, f'⛔ سهمیهٔ روزانهٔ شما ({limit} سؤال) تمام شده است.'
    _last_ask[(uid, user_id)] = now
    _usage[(uid, user_id, day)] = used + 1
    return True, ''


# ── Chart rendering ────────────────────────────────────────
def render_chart(chart: dict | None, subtitle: str = '') -> bytes | None:
    if not chart or not chart.get('series'):
        return None
    png = None
    if _run_coro is not None:
        try:
            from apex_chart import render_multi_chart_png
            png = _run_coro(render_multi_chart_png(chart, subtitle=subtitle), 40)
        except Exception as e:
            logger.warning('apex chart failed: %s', e)
    if not png and len(chart['series']) == 1:
        try:
            import charts
            s = chart['series'][0]
            rates = [{'value': v, 'created_at': datetime.fromtimestamp(t / 1000, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}
                     for t, v in s['points']]
            png = charts.render_rate_chart(rates, title=s['name'])
        except Exception as e:
            logger.warning('matplotlib chart failed: %s', e)
    return png


# ── Core pipeline (بدون وابستگی به تلگرام — برای تست و Mini App هم استفاده می‌شود) ─────
def answer_question(uid: int, group: dict, settings: dict, question: str, *, with_chart: bool = False) -> dict:
    """→ {'html', 'plan', 'used_llm', 'error', 'facts', 'png'?}
    intentهای alert_* این‌جا اجرا نمی‌شوند (به هویت کاربر تلگرام نیاز دارند) — caller انجامشان می‌دهد."""
    catalog = rq.topic_catalog(group)
    if not catalog:
        return {'html': 'برای این گروه هنوز نرخی تعریف نشده است.', 'plan': None, 'used_llm': False}
    key = (settings.get('gemini_key') or '').strip()
    model = (settings.get('model') or '').strip() or llm_client.DEFAULT_MODEL
    used_llm, err = False, ''
    plan = None
    if key:
        try:
            plan = llm_client.parse_question(key, model, question, catalog, rq.today_context())
            used_llm = True
        except Exception as e:
            err = str(e)
            logger.warning('assistant parse failed: %s', e)
    heur = rq.heuristic_plan(question, catalog)
    plan = rq.sanitize_plan(plan or heur, catalog)
    if plan['intent'] == 'alert_list':
        return {'html': '', 'plan': plan, 'used_llm': used_llm, 'error': err}
    if not plan['topics'] and plan['intent'] != 'unknown':
        plan['topics'] = rq.sanitize_plan(heur, catalog)['topics']
    if plan['intent'] == 'alert_set' and plan.get('target') is None:
        plan['target'] = heur.get('target')
    if not plan['topics']:
        names = '، '.join(t['label'] for t in catalog)
        return {
            'html': ('🤔 متوجه نشدم دربارهٔ کدام نرخ می‌پرسید.\n'
                     f'نرخ‌های موجود: {html.escape(names)}\n\n'
                     'مثال‌ها:\n• «۳ ماه پیش دلار تهران چند بود؟»\n• «نمودار طلا در یک ماه اخیر»\n'
                     '• «طلا و دلار در ۱۰ روز گذشته نسبت به هم»\n• «۱۰ میلیون تومان چند درهم؟»\n'
                     '• «وقتی دلار از ۳۰۰ هزار رد شد خبرم کن»'),
            'plan': plan, 'used_llm': used_llm, 'error': err,
        }
    if plan['intent'] == 'alert_set':
        return {'html': '', 'plan': plan, 'used_llm': used_llm, 'error': err}
    if plan['intent'] == 'unknown':
        plan['intent'] = 'latest'
    facts = rq.execute(uid, group.get('id'), plan, catalog)
    block = rq.facts_block(facts)
    paragraph = ''
    has_data = (any(not it.get('missing') for it in facts.get('items', []))
                or facts.get('conversion') or (facts.get('correlation') or {}).get('series'))
    if key and used_llm and has_data:
        try:
            paragraph = llm_client.write_answer(key, model, question, facts)
        except Exception as e:
            err = err or str(e)
            logger.warning('assistant answer failed: %s', e)
    out = block
    if paragraph:
        out += '\n\n💬 ' + html.escape(paragraph)
    res = {'html': out, 'plan': plan, 'used_llm': used_llm, 'error': err, 'facts': facts}
    if with_chart and facts.get('_chart'):
        p = facts.get('period') or {}
        sub = f"{rq._fa(p['from']['jalali_text'])} تا {rq._fa(p['to']['jalali_text'])}" if p else ''
        res['png'] = render_chart(facts['_chart'], subtitle=sub)
    return res


# ── Alerts ─────────────────────────────────────────────────
def _can_dm(token: str, user_id: int) -> bool:
    return bool(bot_api(token, 'sendChatAction', {'chat_id': user_id, 'action': 'typing'}).get('ok'))


def create_alert(entry: dict, group: dict, plan: dict, user: dict, token: str, bot_username: str) -> tuple[str, dict | None]:
    """→ (html, reply_markup)"""
    uid, settings = entry['uid'], entry['settings']
    catalog = rq.topic_catalog(group)
    labels = {t['topic_id']: t['label'] for t in catalog}
    tids = plan.get('topics') or []
    target = plan.get('target')
    try:
        target = float(target)
    except (TypeError, ValueError):
        target = None
    if not tids or target is None or target <= 0:
        return ('برای هشدار، نام نرخ و قیمت هدف را بنویسید. مثال:\n'
                '«وقتی دلار تهران از ۳۰۰ هزار رد شد خبرم کن»'), None
    tid = tids[0]
    limit = int(settings.get('alert_limit') or 5)
    if store.count_active(user['id'], uid) >= limit:
        return f'⛔ شما {rq._fa(limit)} هشدار فعال دارید (سقف). با /alerts یکی را حذف کنید.', None
    now = rq.latest(uid, group['id'], tid)
    base = now['value'] if now else None
    op = 'above' if base is None or base < target else 'below'
    store.add_alert(owner_uid=uid, group_id=group['id'], topic_id=tid, topic_label=labels.get(tid, ''),
                    tg_user_id=user['id'], tg_user_name=user.get('username') or user.get('first_name') or '',
                    bot_username=bot_username, op=op, target=target, base_value=base)
    word = 'بالاتر' if op == 'above' else 'پایین‌تر'
    text = (f"🔔 هشدار ثبت شد: وقتی <b>{html.escape(labels.get(tid, ''))}</b> {word} از "
            f"<b>{rq.fmt_num(target)}</b> رفت، خبرتان می‌کنم."
            + (f"\nنرخ فعلی: {rq.fmt_num(base)}" if base is not None else '')
            + '\nلیست هشدارها: /alerts')
    markup = None
    if not _can_dm(token, user['id']):
        text += '\n\n⚠️ برای دریافت پیام خصوصی، یک بار ربات را Start کنید:'
        markup = {'inline_keyboard': [[{'text': '🔔 فعال‌سازی هشدارها',
                                        'url': f'https://t.me/{bot_username}?start=alerts'}]]}
    log_event(uid, 'alert_set', user=user.get('username') or user.get('first_name') or '',
              q=f"{labels.get(tid, '')} {op} {target}")
    return text, markup


def alerts_list_message(user_id: int) -> tuple[str, dict | None]:
    rows = store.list_user_alerts(user_id)
    if not rows:
        return ('هشدار فعالی ندارید.\nمثال ساخت هشدار: «وقتی دلار از ۳۰۰ هزار رد شد خبرم کن»'), None
    lines, kb = ['🔔 <b>هشدارهای فعال شما</b>'], []
    for i, a in enumerate(rows, 1):
        word = '≥' if a['op'] == 'above' else '≤'
        lines.append(f"{rq._fa(i)}. {html.escape(a['topic_label'])} {word} {rq.fmt_num(a['target'])}")
        kb.append([{'text': f"❌ حذف {i}. {a['topic_label']} {word} {rq.fmt_num(a['target'])}",
                    'callback_data': f"adel:{a['id']}"}])
    return '\n'.join(lines), {'inline_keyboard': kb}


def check_alerts():
    """هر دقیقه: هشدارهای فعال را با آخرین نرخ مقایسه و در صورت عبور اطلاع می‌دهد."""
    alerts = store.active_alerts()
    if not alerts:
        return
    entries = {e['uid']: e for e in (_registry() if _registry else [])}
    latest_cache: dict[tuple, dict | None] = {}
    for a in alerts:
        entry = entries.get(a['owner_uid'])
        if not entry or not entry['bot_token']:
            continue
        k = (a['owner_uid'], a['group_id'], a['topic_id'])
        if k not in latest_cache:
            latest_cache[k] = rq.latest(a['owner_uid'], a['group_id'], a['topic_id'])
        now = latest_cache[k]
        if not now:
            continue
        v = now['value']
        hit = v >= a['target'] if a['op'] == 'above' else v <= a['target']
        if not hit:
            continue
        at = rq.fmt_local(now['created_at'])
        word = 'از هدف بالاتر رفت' if a['op'] == 'above' else 'از هدف پایین‌تر آمد'
        text = (f"🔔 <b>هشدار قیمت</b>\n<b>{html.escape(a['topic_label'])}</b> {word}:\n"
                f"نرخ فعلی: <b>{rq.fmt_num(v)}</b> (هدف: {rq.fmt_num(a['target'])})\n"
                f"🕒 {rq._when(at)}")
        token = entry['bot_token']
        r = bot_api(token, 'sendMessage', {'chat_id': a['tg_user_id'], 'text': text, 'parse_mode': 'HTML'})
        if not r.get('ok'):
            # پیام خصوصی ممکن نیست (Start نکرده) → در گروه با منشن
            group = next((g for g in entry['groups'] if g.get('id') == a['group_id']), None)
            if group and group.get('telegram_id'):
                mention = f'<a href="tg://user?id={a["tg_user_id"]}">{html.escape(a["tg_user_name"] or "کاربر")}</a>'
                bot_api(token, 'sendMessage', {'chat_id': int(group['telegram_id']), 'parse_mode': 'HTML',
                                               'text': f'{mention}\n{text}'})
        store.mark_fired(a['id'], v)
        log_event(a['owner_uid'], 'alert_fired', user=a['tg_user_name'], q=f"{a['topic_label']} {v}")
        logger.info('alert %s fired (%s %s %s → %s)', a['id'], a['topic_label'], a['op'], a['target'], v)


# ── Weekly report ──────────────────────────────────────────
def _load_state() -> dict:
    try:
        with open(STATE_PATH, 'r', encoding='utf-8') as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_state(s: dict):
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def build_weekly_report(uid: int, group: dict, settings: dict) -> tuple[str, bytes | None]:
    catalog = rq.topic_catalog(group)
    if not catalog:
        return '', None
    labels = {t['topic_id']: t['label'] for t in catalog}
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=7)
    items = []
    for t in catalog:
        st = rq.range_stats(uid, group['id'], t['topic_id'], start, end)
        if st:
            items.append({'topic': t['label'], 'first': st['first'], 'last': st['last'], 'min': st['min'],
                          'max': st['max'], 'change_pct': st['change_pct']})
    if not items:
        return '', None
    p_from, p_to = rq.fmt_local(rq._db_ts(start)), rq.fmt_local(rq._db_ts(end))
    lines = [f"📊 <b>گزارش هفتگی نرخ‌ها</b>",
             f"🗓 {rq._fa(p_from['jalali_text'])} تا {rq._fa(p_to['jalali_text'])}", '']
    for it in items:
        lines.append(f"• <b>{html.escape(it['topic'])}</b>: {rq.fmt_num(it['first'])} ← {rq.fmt_num(it['last'])}  "
                     f"{rq._pct_txt(it['change_pct'])}")
        lines.append(f"   ⬆️ {rq.fmt_num(it['max'])}  ⬇️ {rq.fmt_num(it['min'])}")
    ranked = sorted([i for i in items if i['change_pct'] is not None], key=lambda i: i['change_pct'], reverse=True)
    facts = {'intent': 'weekly_report', 'period': {'from': p_from, 'to': p_to}, 'items': items}
    if len(ranked) >= 2:
        lines.append('')
        lines.append(f"🏆 بیشترین رشد: {html.escape(ranked[0]['topic'])} ({ranked[0]['change_pct']:+.2f}%)")
        lines.append(f"📉 کمترین: {html.escape(ranked[-1]['topic'])} ({ranked[-1]['change_pct']:+.2f}%)")
    # همبستگی دلار تهران و طلای گرمی (اگر هر دو هستند)
    pair = [x for x in (rq.match_topics('دلار', catalog)[:1] + rq.match_topics('طلا', catalog)[:1])]
    if len(pair) == 2 and pair[0] != pair[1]:
        corr = rq.correlate_topics(uid, group['id'], pair, labels, start, end)
        for pr in corr.get('pairs') or []:
            r = f"{pr['correlation']:+.2f}" if pr['correlation'] is not None else '—'
            lines.append(f"🔗 {html.escape(pr['a'])} و {html.escape(pr['b'])}: همبستگی {r} ({pr['label']})")
        facts['correlation'] = {k: v for k, v in corr.items() if not k.startswith('_')}
        facts['correlation']['series'] = [{k: v for k, v in s.items() if not k.startswith('_')} for s in corr['series']]
    key = (settings.get('gemini_key') or '').strip()
    if key:
        try:
            para = llm_client.write_answer(key, (settings.get('model') or '').strip() or llm_client.DEFAULT_MODEL,
                                           'یک جمع‌بندی کوتاه از وضعیت نرخ‌ها در هفته‌ی گذشته بنویس.', facts)
            if para:
                lines += ['', '💬 ' + html.escape(para)]
        except Exception as e:
            logger.warning('weekly paragraph failed: %s', e)
    chart = rq.chart_data(uid, group['id'], [t['topic_id'] for t in catalog][:5], labels, start, end)
    chart['title'] = 'روند هفتگی نرخ‌ها (پایه ۱۰۰)' if chart.get('normalized') else chart.get('title')
    png = render_chart(chart, subtitle=f"{rq._fa(p_from['jalali_text'])} تا {rq._fa(p_to['jalali_text'])}")
    return '\n'.join(lines), png


def send_weekly(entry: dict, group: dict) -> dict:
    text, png = build_weekly_report(entry['uid'], group, entry['settings'])
    if not text:
        return {'ok': False, 'description': 'داده‌ای برای گزارش نیست'}
    token, chat_id = entry['bot_token'], int(group['telegram_id'])
    if png:
        if len(text) <= CAPTION_MAX:
            return bot_send_photo(token, chat_id, png, caption=text)
        bot_send_photo(token, chat_id, png, caption='📊 <b>گزارش هفتگی نرخ‌ها</b>')
    return bot_api(token, 'sendMessage', {'chat_id': chat_id, 'text': text[:4096], 'parse_mode': 'HTML',
                                          'link_preview_options': {'is_disabled': True}})


def check_weekly():
    now = rq.now_local()
    state = _load_state()
    changed = False
    for e in (_registry() if _registry else []):
        w = e['settings'].get('weekly') or {}
        if not w.get('enabled') or not e['bot_token']:
            continue
        try:
            hh, mm = (int(x) for x in str(w.get('time') or '10:00').split(':')[:2])
        except ValueError:
            hh, mm = 10, 0
        if now.weekday() != int(w.get('weekday', 4)) or (now.hour, now.minute) < (hh, mm):
            continue
        week_key = now.strftime('%G-W%V')
        for g in e['groups']:
            if g.get('id') not in set(e['settings'].get('groups') or []) or not g.get('telegram_id'):
                continue
            sk = f"weekly:{e['uid']}:{g['id']}"
            if state.get(sk) == week_key:
                continue
            state[sk] = week_key          # قبل از ارسال — جلوگیری از تکرار در صورت خطا/کندی
            changed = True
            try:
                r = send_weekly(e, g)
                logger.info('weekly report %s/%s sent=%s %s', e['uid'], g['id'], r.get('ok'), r.get('description', ''))
                log_event(e['uid'], 'weekly', user='—', q=g.get('title', ''), error='' if r.get('ok') else r.get('description', ''))
            except Exception:
                logger.exception('weekly report failed')
    if changed:
        _save_state(state)


# ── Telegram handlers ──────────────────────────────────────
def _find_group(entries: list[dict], chat_id) -> tuple[dict | None, dict | None]:
    for e in entries:
        enabled = set(e['settings'].get('groups') or [])
        for g in e['groups']:
            if str(g.get('telegram_id') or '') == str(chat_id) and g.get('id') in enabled:
                return e, g
    return None, None


def _entries_for(token: str) -> list[dict]:
    return [e for e in (_registry() if _registry else []) if e['bot_token'] == token]


def _extract_question(msg: dict, bot_username: str) -> str | None:
    text = msg.get('text') or msg.get('caption') or ''
    if not text:
        return None
    uname = bot_username.lower()
    low = text.lower()
    # پیامی که با گزینه‌ی «بپرس از دستیار» در inline فرستاده شده (via همین ربات)
    if (msg.get('via_bot') or {}).get('username', '').lower() == uname and text.startswith(ASK_PREFIX):
        return text[len(ASK_PREFIX):].strip()
    reply = msg.get('reply_to_message') or {}
    replied_to_bot = (reply.get('from') or {}).get('username', '').lower() == uname
    if low.startswith('/ask'):
        first, _, rest = text.partition(' ')
        if '@' in first and first.split('@', 1)[1].lower() != uname:
            return None
        return rest.strip()
    if f'@{uname}' in low:
        i = low.index(f'@{uname}')
        return (text[:i] + text[i + len(uname) + 1:]).strip()
    if replied_to_bot:
        return text.strip()
    return None


def _is_cmd(text: str, cmd: str, bot_username: str) -> bool:
    first = (text or '').split(' ', 1)[0].lower()
    return first == f'/{cmd}' or first == f'/{cmd}@{bot_username.lower()}'


def _board_markup(entry: dict | None) -> dict | None:
    if not entry or not entry.get('base_url'):
        return None
    return {'inline_keyboard': [[{'text': '📊 تابلو نرخ', 'web_app': {'url': entry['base_url'] + '/board'}}]]}


def _handle_private(token: str, bot_username: str, msg: dict):
    """چت خصوصی: هر کسی (حتی غیرعضو گروه) می‌تواند بپرسد، تابلو را ببیند و هشدار بسازد."""
    chat_id = msg['chat']['id']
    user = msg.get('from') or {}
    text = (msg.get('text') or '').strip()
    store.mark_started(bot_username, user.get('id', 0))
    entry, group = _inline_entry(token)
    base = {'chat_id': chat_id}
    if _is_cmd(text, 'alerts', bot_username):
        t, kb = alerts_list_message(user.get('id', 0))
        bot_api(token, 'sendMessage', {**base, 'text': t, 'parse_mode': 'HTML', **({'reply_markup': kb} if kb else {})})
        return
    if _is_cmd(text, 'board', bot_username):
        kb = _board_markup(entry)
        bot_api(token, 'sendMessage', {**base, 'text': '📊 تابلو نرخ لحظه‌ای را با دکمهٔ زیر باز کنید:' if kb
                                       else 'تابلو هنوز تنظیم نشده است.', **({'reply_markup': kb} if kb else {})})
        return
    question = None
    if _is_cmd(text, 'ask', bot_username):
        question = text.split(' ', 1)[1].strip() if ' ' in text else ''
    elif text and not text.startswith('/'):
        question = text
    if question and entry and group:
        _process_question(token, bot_username, entry, group, chat_id, base, user, question)
        return
    extra = ''
    if text.startswith('/start') and 'alerts' in text:
        extra = '✅ هشدارهای قیمت فعال شد؛ از این به بعد هشدارها را این‌جا دریافت می‌کنید.\n\n'
    if not entry:
        bot_api(token, 'sendMessage', {**base, 'text': extra + 'سلام! دستیار نرخ فعلاً فعال نیست.'})
        return
    kb = _board_markup(entry)
    bot_api(token, 'sendMessage', {
        **base, 'parse_mode': 'HTML', **({'reply_markup': kb} if kb else {}),
        'text': extra + '👋 سلام! من دستیار نرخ هستم. سؤالتان را همین‌جا به فارسی بنویسید، مثلاً:\n'
                '• ۳ ماه پیش دلار تهران چند بود؟\n'
                '• نمودار طلا در یک ماه اخیر\n'
                '• طلا و دلار در ۱۰ روز گذشته نسبت به هم\n'
                '• ۱۰ میلیون تومان چند درهم؟\n'
                '• وقتی دلار از ۳۱۰ هزار رد شد خبرم کن\n\n'
                '📊 تابلو نرخ: /board  ·  🔔 هشدارها: /alerts\n'
                f'⚡ نرخ سریع در هر چت: <code>@{html.escape(bot_username)} دلار</code>',
    })


def _send_answer(token: str, chat_id, send_base: dict, wait: dict, text: str, png: bytes | None) -> dict:
    """ارسال جواب: اگر چارت دارد عکس + caption؛ وگرنه ویرایش پیام انتظار."""
    if png:
        if wait.get('ok'):
            bot_api(token, 'deleteMessage', {'chat_id': chat_id, 'message_id': wait['result']['message_id']})
        extra = {k: v for k, v in send_base.items() if k not in ('chat_id',)}
        if len(text) <= CAPTION_MAX:
            return bot_send_photo(token, chat_id, png, caption=text, extra=extra)
        r = bot_send_photo(token, chat_id, png, caption='📊', extra=extra)
        if r.get('ok'):
            send_base = {**send_base, 'reply_to_message_id': r['result']['message_id']}
        return bot_api(token, 'sendMessage', {**send_base, 'text': text[:4096], 'parse_mode': 'HTML',
                                              'link_preview_options': {'is_disabled': True}})
    if wait.get('ok'):
        return bot_api(token, 'editMessageText', {'chat_id': chat_id, 'message_id': wait['result']['message_id'],
                                                  'text': text[:4096], 'parse_mode': 'HTML',
                                                  'link_preview_options': {'is_disabled': True}})
    return bot_api(token, 'sendMessage', {**send_base, 'text': text[:4096], 'parse_mode': 'HTML'})


def _handle_message(token: str, bot_username: str, msg: dict):
    chat = msg.get('chat') or {}
    if chat.get('type') == 'private':
        _handle_private(token, bot_username, msg)
        return
    raw = (msg.get('text') or '')
    is_alerts_cmd = _is_cmd(raw, 'alerts', bot_username)
    question = None if is_alerts_cmd else _extract_question(msg, bot_username)
    if raw.startswith('/') or question is not None:
        logger.info('msg chat=%s thread=%s cmd=%r triggered=%s', chat.get('id'), msg.get('message_thread_id'),
                    raw[:40], question is not None or is_alerts_cmd)
    if question is None and not is_alerts_cmd:
        return
    entry, group = _find_group(_entries_for(token), chat.get('id'))
    if not entry:
        logger.info('chat %s is not an enabled group for this bot', chat.get('id'))
        return
    uid, settings = entry['uid'], entry['settings']
    user = msg.get('from') or {}
    user_id = user.get('id', 0)
    who = user.get('username') or user.get('first_name') or str(user_id)
    send_base = {'chat_id': chat['id'], 'reply_to_message_id': msg['message_id'],
                 'allow_sending_without_reply': True}
    if msg.get('is_topic_message') and msg.get('message_thread_id'):
        send_base['message_thread_id'] = msg['message_thread_id']

    if is_alerts_cmd:
        t, kb = alerts_list_message(user_id)
        bot_api(token, 'sendMessage', {**send_base, 'text': t, 'parse_mode': 'HTML', **({'reply_markup': kb} if kb else {})})
        return
    if not question:
        bot_api(token, 'sendMessage', {**send_base, 'parse_mode': 'HTML', 'text':
                '👋 سؤالتان را بعد از منشن یا /ask بنویسید. مثال‌ها:\n'
                f'<code>@{html.escape(bot_username)} ۳ ماه پیش دلار تهران چند بود؟</code>\n'
                '<code>/ask نمودار طلا در یک ماه اخیر</code>\n'
                '<code>/ask طلا و دلار در ۱۰ روز گذشته نسبت به هم</code>\n'
                '<code>/ask وقتی دلار از ۳۰۰ هزار رد شد خبرم کن</code>'})
        return
    _process_question(token, bot_username, entry, group, chat['id'], send_base, user, question)


def _process_question(token: str, bot_username: str, entry: dict, group: dict, chat_id, send_base: dict,
                      user: dict, question: str):
    """پاسخ به یک سؤال (گروه یا چت خصوصی): سهمیه، کش، pipeline، چارت، هشدار."""
    uid, settings = entry['uid'], entry['settings']
    user_id = user.get('id', 0)
    who = user.get('username') or user.get('first_name') or str(user_id)
    chat = {'id': chat_id}
    now = time.time()
    cache_key = (chat['id'], rq._norm(question))
    hit = _cache.get(cache_key)
    if hit and now - hit[0] < CACHE_TTL and not hit[2]:
        bot_api(token, 'sendMessage', {**send_base, 'parse_mode': 'HTML', 'text': hit[1]})
        log_event(uid, 'cache', user=who, q=question[:200])
        return
    ok, why = consume_quota(uid, user_id, settings)
    if not ok:
        if why != 'cooldown':
            bot_api(token, 'sendMessage', {**send_base, 'text': why})
            log_event(uid, 'limit', user=who, q=question[:200])
        return

    wait = bot_api(token, 'sendMessage', {**send_base, 'text': '⏳ در حال بررسی…'})
    t0 = time.time()
    png = None
    try:
        res = answer_question(uid, group, settings, question, with_chart=True)
        text, png = res['html'], res.get('png')
        intent = (res.get('plan') or {}).get('intent')
        if intent == 'alert_set':
            text, markup = create_alert(entry, group, res['plan'], user, token, bot_username)
            if wait.get('ok'):
                bot_api(token, 'deleteMessage', {'chat_id': chat['id'], 'message_id': wait['result']['message_id']})
            r = bot_api(token, 'sendMessage', {**send_base, 'text': text, 'parse_mode': 'HTML',
                                               **({'reply_markup': markup} if markup else {})})
            log_event(uid, 'ask', user=who, q=question[:200], intent=intent, llm=res.get('used_llm'),
                      ms=int((time.time() - t0) * 1000), error=res.get('error') or '')
            return
        if intent == 'alert_list':
            text, markup = alerts_list_message(user_id)
            if wait.get('ok'):
                bot_api(token, 'deleteMessage', {'chat_id': chat['id'], 'message_id': wait['result']['message_id']})
            bot_api(token, 'sendMessage', {**send_base, 'text': text, 'parse_mode': 'HTML',
                                           **({'reply_markup': markup} if markup else {})})
            return
    except Exception as e:
        logger.exception('assistant failed')
        res = {'error': str(e), 'used_llm': False, 'plan': None}
        text = '⚠️ خطا در پردازش سؤال. لطفاً دوباره تلاش کنید.'
    r = _send_answer(token, chat['id'], send_base, wait, text, png)
    if r.get('ok') and not res.get('error'):
        _cache[cache_key] = (now, text, bool(png))
    logger.info('answered chat=%s intent=%s topics=%s llm=%s chart=%s ms=%d sent=%s err=%s', chat['id'],
                (res.get('plan') or {}).get('intent'), (res.get('plan') or {}).get('topics'), res.get('used_llm'),
                bool(png), int((time.time() - t0) * 1000), r.get('ok'), res.get('error') or r.get('description', ''))
    log_event(uid, 'ask', user=who, q=question[:200], intent=(res.get('plan') or {}).get('intent'),
              llm=res.get('used_llm'), ms=int((time.time() - t0) * 1000),
              error=res.get('error') or ('' if r.get('ok') else r.get('description', '')))


def _handle_callback(token: str, cq: dict):
    data = cq.get('data') or ''
    user_id = (cq.get('from') or {}).get('id', 0)
    if data.startswith('adel:'):
        try:
            aid = int(data.split(':', 1)[1])
        except ValueError:
            aid = 0
        ok = store.delete_alert(aid, user_id)
        bot_api(token, 'answerCallbackQuery', {'callback_query_id': cq['id'],
                                               'text': 'هشدار حذف شد ✓' if ok else 'این هشدار مال شما نیست یا قبلاً حذف شده',
                                               'show_alert': not ok})
        if ok and cq.get('message'):
            t, kb = alerts_list_message(user_id)
            bot_api(token, 'editMessageText', {'chat_id': cq['message']['chat']['id'],
                                               'message_id': cq['message']['message_id'], 'text': t,
                                               'parse_mode': 'HTML', **({'reply_markup': kb} if kb else {})})
        return
    bot_api(token, 'answerCallbackQuery', {'callback_query_id': cq['id']})


def pick_rate_group(groups: list[dict], enabled_ids) -> dict | None:
    """از بین گروه‌های دستیار-فعال، گروهی که بیشترین نرخ را دارد (گروه بدون نرخ، مثل «تست»، انتخاب نشود).
    برای جاهایی که چت گروه مشخص نیست: Mini App و inline."""
    enabled = set(enabled_ids or [])
    best, best_n = None, 0
    for g in groups:
        if g.get('id') not in enabled:
            continue
        n = len(rq.topic_catalog(g))
        if n > best_n:
            best, best_n = g, n
    return best


def _inline_entry(token: str):
    for e in _entries_for(token):
        g = pick_rate_group(e['groups'], e['settings'].get('groups'))
        if g:
            return e, g
    return None, None


def _handle_inline(token: str, iq: dict):
    entry, group = _inline_entry(token)
    if not entry:
        bot_api(token, 'answerInlineQuery', {'inline_query_id': iq['id'], 'results': [], 'cache_time': 10})
        return
    catalog = rq.topic_catalog(group)
    q = (iq.get('query') or '').strip()
    tids = rq.match_topics(q, catalog) if q else [t['topic_id'] for t in catalog]
    labels = {t['topic_id']: t['label'] for t in catalog}
    results, lines = [], []
    # سؤال واقعی (نه فقط نام یک ارز) → گزینه‌ی اول: فرستادن سؤال به دستیار
    ask_result = None
    if q and (len(q.split()) >= 2 or not tids):
        ask_result = {
            'type': 'article', 'id': 'ask',
            'title': '🤖 بپرس از دستیار',
            'description': q[:120],
            'input_message_content': {'message_text': ASK_PREFIX + q},
        }
    for tid in tids[:20]:
        now = rq.latest(entry['uid'], group['id'], tid)
        if not now:
            continue
        last2 = rq.range_stats(entry['uid'], group['id'], tid,
                               datetime.fromtimestamp(time.time() - 86400, timezone.utc),
                               datetime.now(timezone.utc))
        at = rq.fmt_local(now['created_at'])
        chg = rq._pct_txt(last2['change_pct']) if last2 else ''
        val = rq.fmt_num(now['value'])
        line = f"<b>{html.escape(labels[tid])}</b>: <b>{val}</b>  {chg}\n🕒 {at['time']} · {rq._fa(at['jalali_text'])}"
        lines.append(line)
        results.append({
            'type': 'article', 'id': f'r{tid}',
            'title': f"{labels[tid]}: {val}",
            'description': f"{chg.replace('🟢 ', '').replace('🔴 ', '')} · ساعت {at['time']}".strip(' ·'),
            'input_message_content': {'message_text': line, 'parse_mode': 'HTML'},
        })
    if len(lines) > 1:
        results.insert(0, {
            'type': 'article', 'id': 'all',
            'title': '📊 همهٔ نرخ‌ها' if not q else f'📊 همهٔ نتایج «{q}»',
            'description': f'{len(lines)} نرخ',
            'input_message_content': {'message_text': '\n\n'.join(lines), 'parse_mode': 'HTML'},
        })
    if ask_result:
        results.insert(0, ask_result)
    bot_api(token, 'answerInlineQuery', {'inline_query_id': iq['id'], 'results': results[:50],
                                         'cache_time': 15, 'is_personal': False})


# ── Polling ────────────────────────────────────────────────
class _Poller:
    def __init__(self, token: str, bot_username: str):
        self.token = token
        self.bot_username = bot_username
        self.state = 'starting'
        self.error = ''
        self.last_update = ''
        self.stop_flag = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name=f'assist-poll-{bot_username}')

    def run(self):
        offset = None
        me = bot_api(self.token, 'getMe')
        if me.get('ok'):
            self.bot_username = me['result'].get('username') or self.bot_username
        # منوی دستورها (در گروه‌ها با انتخاب از منو، /ask@bot فرستاده می‌شود)
        bot_api(self.token, 'setMyCommands', {
            'commands': [{'command': 'ask', 'description': 'سؤال از دستیار نرخ — مثال: /ask دلار ۳ ماه پیش'},
                         {'command': 'alerts', 'description': 'هشدارهای قیمت من'}],
            'scope': {'type': 'all_group_chats'},
        })
        bot_api(self.token, 'setMyCommands', {
            'commands': [{'command': 'start', 'description': 'شروع و راهنما'},
                         {'command': 'board', 'description': 'تابلو نرخ لحظه‌ای'},
                         {'command': 'alerts', 'description': 'هشدارهای قیمت من'}],
            'scope': {'type': 'all_private_chats'},
        })
        # دکمه‌ی همیشگی «تابلو نرخ» کنار کادر پیام در چت خصوصی
        entry = next(iter(_entries_for(self.token)), None)
        if entry and entry.get('base_url'):
            r = bot_api(self.token, 'setChatMenuButton', {'menu_button': {
                'type': 'web_app', 'text': 'تابلو نرخ', 'web_app': {'url': entry['base_url'] + '/board'}}})
            logger.info('menu button set=%s %s', r.get('ok'), r.get('description', ''))
        logger.info('poller started for @%s', self.bot_username)
        while not self.stop_flag.is_set():
            payload = {'timeout': 25, 'allowed_updates': ['message', 'inline_query', 'callback_query']}
            if offset is not None:
                payload['offset'] = offset
            r = bot_api(self.token, 'getUpdates', payload, timeout=35)
            if not r.get('ok'):
                code = r.get('error_code')
                desc = r.get('description', '')
                if self.state != 'error':
                    logger.warning('getUpdates failed for @%s: %s %s', self.bot_username, code, desc)
                self.state = 'error'
                if code == 409:
                    self.error = ('این ربات webhook دارد یا برنامهٔ دیگری با آن getUpdates می‌کند '
                                  f'(Conflict). {desc}')
                    self.stop_flag.wait(60)
                elif code == 401:
                    self.error = 'توکن ربات نامعتبر است.'
                    self.stop_flag.wait(300)
                else:
                    self.error = desc
                    self.stop_flag.wait(10)
                continue
            self.state, self.error = 'running', ''
            for upd in r.get('result') or []:
                offset = upd['update_id'] + 1
                self.last_update = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
                if 'message' in upd:
                    _pool.submit(self._safe, _handle_message, self.token, self.bot_username, upd['message'])
                elif 'inline_query' in upd:
                    _pool.submit(self._safe, _handle_inline, self.token, upd['inline_query'])
                elif 'callback_query' in upd:
                    _pool.submit(self._safe, _handle_callback, self.token, upd['callback_query'])
        self.state = 'stopped'

    @staticmethod
    def _safe(fn, *a):
        try:
            fn(*a)
        except Exception:
            logger.exception('assistant handler error')


def _sync():
    entries = _registry() if _registry else []
    wanted = {}
    for e in entries:
        if e['settings'].get('enabled') and e['bot_token'] and e['settings'].get('groups'):
            wanted[e['bot_token']] = e['bot_username']
    with _lock:
        for tok in list(_pollers):
            if tok not in wanted:
                _pollers.pop(tok).stop_flag.set()
        for tok, uname in wanted.items():
            if tok not in _pollers:
                p = _Poller(tok, uname)
                _pollers[tok] = p
                p.thread.start()


def _manager():
    tick = 0
    while True:
        try:
            if tick % 30 == 0:
                _sync()
            if tick % 60 == 0:
                check_alerts()
                check_weekly()
        except Exception:
            logger.exception('assistant manager tick failed')
        tick += 1
        time.sleep(1)


def start(registry, run_coro=None):
    """فقط در پروسه‌ی leader صدا زده می‌شود. run_coro: اجرای coroutine روی event loop تلگرام."""
    global _registry, _run_coro
    _registry = registry
    _run_coro = run_coro
    try:
        store.init()
    except Exception:
        logger.exception('assistant store init failed')
    threading.Thread(target=_manager, daemon=True, name='assist-manager').start()


def refresh():
    """بعد از ذخیره‌ی تنظیمات، بدون انتظار ۳۰ ثانیه."""
    if _registry:
        threading.Thread(target=_sync, daemon=True).start()
