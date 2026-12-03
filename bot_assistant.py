"""دستیار نرخ ربات تلگرام (Bot API، long-polling داخل پروسه‌ی پنل).

- سؤال هوشمند: منشن ربات، ریپلای به پیام ربات یا /ask در گروه‌های فعال‌شده
  → LLM سؤال را به plan تبدیل می‌کند، rate_query اعداد را حساب می‌کند،
    LLM یک پاراگراف تحلیل می‌نویسد. اگر LLM در دسترس نباشد، plan تقریبی + فقط اعداد.
- inline سریع (@bot دلار): کارت آخرین نرخ‌ها بدون LLM.

panel یک registry می‌دهد: لیست entryها برای هر کاربر با دستیار فعال:
  {uid, bot_token, bot_username, settings, groups}
"""
from __future__ import annotations

import html
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import llm_client
import rate_query as rq

logger = logging.getLogger('telefilter.assistant')

_registry = None            # callable → list[entry]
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


# ── Core pipeline (بدون وابستگی به تلگرام — برای تست هم استفاده می‌شود) ─────
def answer_question(uid: int, group: dict, settings: dict, question: str) -> dict:
    """→ {'html', 'plan', 'used_llm', 'error'}"""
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
    if not plan['topics'] and plan['intent'] != 'unknown':
        plan['topics'] = rq.sanitize_plan(heur, catalog)['topics']
    if not plan['topics']:
        names = '، '.join(t['label'] for t in catalog)
        return {
            'html': ('🤔 متوجه نشدم دربارهٔ کدام نرخ می‌پرسید.\n'
                     f'نرخ‌های موجود: {html.escape(names)}\n\n'
                     'مثال: «۳ ماه پیش دلار تهران چند بود؟» یا «روند طلا در هفته گذشته»'),
            'plan': plan, 'used_llm': used_llm, 'error': err,
        }
    if plan['intent'] == 'unknown':
        plan['intent'] = 'latest'
    facts = rq.execute(uid, group.get('id'), plan, catalog)
    block = rq.facts_block(facts)
    paragraph = ''
    if key and used_llm and any(not it.get('missing') for it in facts.get('items', [])):
        try:
            paragraph = llm_client.write_answer(key, model, question, facts)
        except Exception as e:
            err = err or str(e)
            logger.warning('assistant answer failed: %s', e)
    out = block
    if paragraph:
        out += '\n\n💬 ' + html.escape(paragraph)
    return {'html': out, 'plan': plan, 'used_llm': used_llm, 'error': err, 'facts': facts}


# ── Telegram handlers ──────────────────────────────────────
def _find_group(entries: list[dict], chat_id) -> tuple[dict | None, dict | None]:
    for e in entries:
        enabled = set(e['settings'].get('groups') or [])
        for g in e['groups']:
            if str(g.get('telegram_id') or '') == str(chat_id) and g.get('id') in enabled:
                return e, g
    return None, None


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


def _handle_message(token: str, bot_username: str, msg: dict):
    chat = msg.get('chat') or {}
    if chat.get('type') == 'private':
        q = msg.get('text') or ''
        if q.startswith('/start') or q:
            bot_api(token, 'sendMessage', {
                'chat_id': chat['id'],
                'text': 'سلام! سؤال‌های نرخ را در گروه بپرسید: ربات را منشن کنید یا از /ask استفاده کنید.\n'
                        f'برای دیدن سریع نرخ‌ها در هر چتی بنویسید: @{bot_username} دلار',
            })
        return
    question = _extract_question(msg, bot_username)
    raw = (msg.get('text') or '')
    if raw.startswith('/') or question is not None:
        logger.info('msg chat=%s thread=%s cmd=%r triggered=%s', chat.get('id'), msg.get('message_thread_id'),
                    raw[:40], question is not None)
    if question is None:
        return
    entries = _registry() if _registry else []
    entries = [e for e in entries if e['bot_token'] == token]
    entry, group = _find_group(entries, chat.get('id'))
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
    if not question:
        bot_api(token, 'sendMessage', {**send_base, 'parse_mode': 'HTML', 'text':
                '👋 سؤالتان را بعد از منشن بنویسید. مثال:\n'
                f'<code>@{html.escape(bot_username)} ۳ ماه پیش دلار تهران چند بود؟</code>\n'
                f'<code>/ask روند طلا در هفته گذشته</code>'})
        return

    now = time.time()
    if now - _last_ask.get((uid, user_id), 0) < COOLDOWN:
        return
    _last_ask[(uid, user_id)] = now
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    limit = int(settings.get('daily_limit') or 0)
    used = _usage.get((uid, user_id, day), 0)
    if limit and used >= limit:
        bot_api(token, 'sendMessage', {**send_base, 'text': f'⛔ سهمیهٔ روزانهٔ شما ({limit} سؤال) تمام شده است.'})
        log_event(uid, 'limit', user=who, q=question[:200])
        return

    cache_key = (chat['id'], rq._norm(question))
    hit = _cache.get(cache_key)
    if hit and now - hit[0] < CACHE_TTL:
        bot_api(token, 'sendMessage', {**send_base, 'parse_mode': 'HTML', 'text': hit[1]})
        log_event(uid, 'cache', user=who, q=question[:200])
        return

    _usage[(uid, user_id, day)] = used + 1
    wait = bot_api(token, 'sendMessage', {**send_base, 'text': '⏳ در حال بررسی…'})
    t0 = time.time()
    try:
        res = answer_question(uid, group, settings, question)
        text = res['html']
    except Exception as e:
        logger.exception('assistant failed')
        res = {'error': str(e), 'used_llm': False, 'plan': None}
        text = '⚠️ خطا در پردازش سؤال. لطفاً دوباره تلاش کنید.'
    if len(text) > 4000:
        text = text[:3990] + '…'
    if wait.get('ok'):
        r = bot_api(token, 'editMessageText', {'chat_id': chat['id'], 'message_id': wait['result']['message_id'],
                                               'text': text, 'parse_mode': 'HTML',
                                               'link_preview_options': {'is_disabled': True}})
    else:
        r = bot_api(token, 'sendMessage', {**send_base, 'text': text, 'parse_mode': 'HTML'})
    if r.get('ok') and not res.get('error'):
        _cache[cache_key] = (now, text)
    logger.info('answered chat=%s intent=%s topics=%s llm=%s ms=%d sent=%s err=%s', chat['id'],
                (res.get('plan') or {}).get('intent'), (res.get('plan') or {}).get('topics'), res.get('used_llm'),
                int((time.time() - t0) * 1000), r.get('ok'), res.get('error') or r.get('description', ''))
    log_event(uid, 'ask', user=who, q=question[:200], intent=(res.get('plan') or {}).get('intent'),
              llm=res.get('used_llm'), ms=int((time.time() - t0) * 1000),
              error=res.get('error') or ('' if r.get('ok') else r.get('description', '')))


def _inline_entry(token: str):
    entries = [e for e in (_registry() if _registry else []) if e['bot_token'] == token]
    for e in entries:
        enabled = set(e['settings'].get('groups') or [])
        for g in e['groups']:
            if g.get('id') in enabled:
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
            'commands': [{'command': 'ask', 'description': 'سؤال از دستیار نرخ — مثال: /ask دلار ۳ ماه پیش'}],
            'scope': {'type': 'all_group_chats'},
        })
        logger.info('poller started for @%s', self.bot_username)
        while not self.stop_flag.is_set():
            payload = {'timeout': 25, 'allowed_updates': ['message', 'inline_query']}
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
    while True:
        try:
            _sync()
        except Exception:
            logger.exception('assistant sync failed')
        time.sleep(30)


def start(registry):
    """فقط در پروسه‌ی leader صدا زده می‌شود."""
    global _registry
    _registry = registry
    threading.Thread(target=_manager, daemon=True, name='assist-manager').start()


def refresh():
    """بعد از ذخیره‌ی تنظیمات، بدون انتظار ۳۰ ثانیه."""
    if _registry:
        threading.Thread(target=_sync, daemon=True).start()
