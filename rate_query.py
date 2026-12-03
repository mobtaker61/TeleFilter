"""موتور کوئری نرخ برای دستیار ربات.

اصل: همه‌ی اعداد این‌جا از rate_history محاسبه می‌شوند؛ LLM فقط سؤال را به یک
plan ساختاریافته تبدیل می‌کند و از روی facts یک پاراگراف می‌نویسد.

plan:
  {
    "intent": "latest" | "point" | "range" | "compare" | "convert" | "unknown",
    "topics": [topic_id, ...],
    "date":  DateSpec | null,           # point
    "start": DateSpec | null,           # range
    "end":   DateSpec | null,           # range (پیش‌فرض: الان)
    "amount": number | null             # convert
  }
DateSpec:
  {"ago": {"n": 3, "unit": "day|week|month|year"}}
  {"jalali": [1405, 6, 1]}   |   {"gregorian": [2026, 8, 23]}   |   {"today": true}
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone

from config_util import DB_PATH

LOCAL_TZ = timezone(timedelta(hours=4))    # Asia/Dubai — هم‌راستا با forwarder
FA_DIGITS = str.maketrans('0123456789', '۰۱۲۳۴۵۶۷۸۹')
TO_EN_DIGITS = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
JALALI_MONTHS = ('فروردین', 'اردیبهشت', 'خرداد', 'تیر', 'مرداد', 'شهریور',
                 'مهر', 'آبان', 'آذر', 'دی', 'بهمن', 'اسفند')
INTENTS = ('latest', 'point', 'range', 'compare', 'convert', 'unknown')


# ── Calendar ───────────────────────────────────────────────
def to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def to_gregorian(jy: int, jm: int, jd: int) -> tuple[int, int, int]:
    jy += 1595
    days = -355668 + (365 * jy) + ((jy // 33) * 8) + (((jy % 33) + 3) // 4) + jd
    days += (jm - 1) * 31 if jm < 7 else ((jm - 7) * 30) + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or (gy % 400 == 0)
    months = (0, 31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    gm = 1
    while gm <= 12 and gd > months[gm]:
        gd -= months[gm]
        gm += 1
    return gy, gm, gd


def now_local() -> datetime:
    return datetime.now(timezone.utc).astimezone(LOCAL_TZ)


def today_context() -> dict:
    n = now_local()
    jy, jm, jd = to_jalali(n.year, n.month, n.day)
    return {
        'gregorian': n.strftime('%Y-%m-%d'),
        'jalali': f'{jy}/{jm:02d}/{jd:02d}',
        'weekday': n.strftime('%A'),
        'time': n.strftime('%H:%M'),
    }


def resolve_date(spec, *, end_of_day: bool = False) -> datetime | None:
    """DateSpec → datetime آگاه از منطقه‌ی زمانی (UTC). برای تاریخ‌های روزی:
    end_of_day=True یعنی آخر همان روز (برای «نرخ در فلان روز» = آخرین نرخ آن روز)."""
    if not isinstance(spec, dict):
        return None
    now = now_local()
    try:
        if spec.get('today'):
            return now.astimezone(timezone.utc)
        if 'ago' in spec:
            a = spec['ago'] or {}
            n = max(0, min(int(float(a.get('n', 0))), 3650))
            unit = str(a.get('unit', 'day')).lower().rstrip('s')
            days = {'day': 1, 'week': 7, 'month': 30, 'year': 365}.get(unit)
            if unit == 'hour':
                return (now - timedelta(hours=n)).astimezone(timezone.utc)
            if days is None:
                return None
            return (now - timedelta(days=n * days)).astimezone(timezone.utc)
        if 'jalali' in spec:
            jy, jm, jd = (int(x) for x in spec['jalali'][:3])
            if jy < 100:
                jy += 1400
            gy, gm, gd = to_gregorian(jy, jm, jd)
        elif 'gregorian' in spec:
            gy, gm, gd = (int(x) for x in spec['gregorian'][:3])
        else:
            return None
        d = datetime(gy, gm, gd, 23, 59, 59, tzinfo=LOCAL_TZ) if end_of_day \
            else datetime(gy, gm, gd, 0, 0, 0, tzinfo=LOCAL_TZ)
        if d > now:
            d = now
        return d.astimezone(timezone.utc)
    except (ValueError, TypeError, KeyError, IndexError):
        return None


def _db_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _parse_ts(s: str) -> datetime:
    return datetime.strptime(s[:19].replace('T', ' '), '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)


def fmt_local(s: str) -> dict:
    """created_at (UTC) → اطلاعات نمایشی محلی."""
    d = _parse_ts(s).astimezone(LOCAL_TZ)
    jy, jm, jd = to_jalali(d.year, d.month, d.day)
    return {
        'gregorian': d.strftime('%Y-%m-%d'),
        'jalali': f'{jy}/{jm:02d}/{jd:02d}',
        'jalali_text': f'{jd} {JALALI_MONTHS[jm - 1]} {jy}',
        'time': d.strftime('%H:%M'),
    }


def fmt_num(v: float | None) -> str:
    if v is None:
        return '—'
    v = float(v)
    if v == int(v):
        return f'{int(v):,}'
    return f'{v:,.4f}'.rstrip('0').rstrip('.') if abs(v) < 10 else f'{v:,.2f}'


def pct(a: float | None, b: float | None) -> float | None:
    """درصد تغییر از a به b."""
    if a in (None, 0) or b is None:
        return None
    return (float(b) - float(a)) / abs(float(a)) * 100.0


# ── DB helpers ─────────────────────────────────────────────
def _conn():
    c = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def value_at(uid: int, gid: str, tid: int, when: datetime) -> dict | None:
    """آخرین نرخ ثبت‌شده تا لحظه‌ی when؛ اگر قبل از آن داده‌ای نبود، اولین نرخ بعدش."""
    with _conn() as c:
        r = c.execute(
            'SELECT value, created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'AND created_at<=? ORDER BY created_at DESC LIMIT 1',
            (uid, gid, int(tid), _db_ts(when)),
        ).fetchone()
        exact = True
        if not r:
            exact = False
            r = c.execute(
                'SELECT value, created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
                'AND created_at>? ORDER BY created_at ASC LIMIT 1',
                (uid, gid, int(tid), _db_ts(when)),
            ).fetchone()
    if not r:
        return None
    return {'value': float(r['value']), 'created_at': r['created_at'], 'before_data': not exact}


def latest(uid: int, gid: str, tid: int) -> dict | None:
    return value_at(uid, gid, tid, datetime.now(timezone.utc) + timedelta(minutes=1))


def range_stats(uid: int, gid: str, tid: int, start: datetime, end: datetime) -> dict | None:
    with _conn() as c:
        agg = c.execute(
            'SELECT COUNT(*) n, MIN(value) lo, MAX(value) hi, AVG(value) av FROM rate_history '
            'WHERE user_id=? AND group_id=? AND topic_id=? AND created_at BETWEEN ? AND ?',
            (uid, gid, int(tid), _db_ts(start), _db_ts(end)),
        ).fetchone()
        if not agg or not agg['n']:
            return None
        args = (uid, gid, int(tid), _db_ts(start), _db_ts(end))
        first = c.execute(
            'SELECT value, created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'AND created_at BETWEEN ? AND ? ORDER BY created_at ASC LIMIT 1', args).fetchone()
        last = c.execute(
            'SELECT value, created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'AND created_at BETWEEN ? AND ? ORDER BY created_at DESC LIMIT 1', args).fetchone()
        lo_at = c.execute(
            'SELECT created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'AND created_at BETWEEN ? AND ? AND value=? ORDER BY created_at ASC LIMIT 1',
            args + (agg['lo'],)).fetchone()
        hi_at = c.execute(
            'SELECT created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'AND created_at BETWEEN ? AND ? AND value=? ORDER BY created_at ASC LIMIT 1',
            args + (agg['hi'],)).fetchone()
    return {
        'count': int(agg['n']),
        'min': float(agg['lo']), 'min_at': lo_at['created_at'] if lo_at else None,
        'max': float(agg['hi']), 'max_at': hi_at['created_at'] if hi_at else None,
        'avg': float(agg['av']),
        'first': float(first['value']), 'first_at': first['created_at'],
        'last': float(last['value']), 'last_at': last['created_at'],
        'change_pct': pct(first['value'], last['value']),
    }


def data_span(uid: int, gid: str, tid: int) -> dict | None:
    with _conn() as c:
        first = c.execute(
            'SELECT created_at FROM rate_history WHERE user_id=? AND group_id=? AND topic_id=? '
            'ORDER BY created_at ASC LIMIT 1', (uid, gid, int(tid))).fetchone()
    return {'first_at': first['created_at']} if first else None


# ── Topics ─────────────────────────────────────────────────
def topic_catalog(group: dict) -> list[dict]:
    """تاپیک‌های نرخ‌دار گروه (هر تاپیکی که rate دارد: چارت یا parse_value)."""
    out = []
    for t in group.get('topics') or []:
        tid = int(t.get('topic_id') or 0)
        if not tid:
            continue
        has_value_source = any(
            s.get('type') == 'api' or s.get('value_regex') for s in (t.get('sources') or [])
        )
        if not (t.get('chart_enabled') or t.get('forum_rate_enabled') or has_value_source):
            continue
        label = (t.get('chart_label') or t.get('name') or f'Topic {tid}').strip()
        out.append({'topic_id': tid, 'label': label, 'name': (t.get('name') or '').strip()})
    return out


_NORMALIZE = str.maketrans({'ي': 'ی', 'ك': 'ک', 'ى': 'ی', 'ۀ': 'ه', 'ة': 'ه', '‌': ' '})


def _norm(s: str) -> str:
    s = re.sub(r'[^\w\s]', ' ', (s or '').translate(_NORMALIZE).lower())
    return re.sub(r'\s+', ' ', s).strip()


def match_topics(text: str, catalog: list[dict]) -> list[int]:
    """تطبیق ساده‌ی کلیدواژه (برای inline و fallback بدون LLM)."""
    q = _norm(text)
    if not q:
        return []
    aliases = {
        'دلار ایران': 'تهران', 'دلار آزاد': 'تهران', 'دلار افغانستان': 'هرات',
        'اماراتی': 'درهم', 'امارات': 'درهم', 'ترکیه': 'لیر', 'لیره': 'لیر',
        'اونس': 'انس', 'سکه': 'طلا', 'گرم طلا': 'گرمی', 'طلای': 'طلا',
    }
    for k, v in aliases.items():
        if k in q:
            q += ' ' + v
    q_words = set(q.split())
    cands = []      # (topic_id, matched words, all words)
    for t in catalog:
        words = {w for w in _norm(t['label'] + ' ' + t['name']).split() if len(w) > 1}
        # تطبیق کامل یا پیشوند کلمه (طلای، درهمی) — نه زیررشته («انس» در «افغانستان»)
        matched = {w for w in words if w in q_words or (len(w) > 2 and any(x.startswith(w) for x in q_words))}
        if matched:
            cands.append((t['topic_id'], frozenset(matched), words))
    if not cands:
        return []
    # کاندیدی که کلمه‌های تطبیقش زیرمجموعه‌ی سخت کاندید دیگری است حذف می‌شود:
    # «دلار هرات» → هرات {دلار،هرات} تهران {دلار} را کنار می‌زند؛ «انس طلا» → گرمی حذف.
    cands = [c for c in cands if not any(c[1] < o[1] for o in cands)]
    # کاندیدهایی با دقیقاً همان کلمه‌های تطبیق = ابهام واقعی («دلار» تنها، «طلا» تنها) → پیش‌فرض
    prefs = {'دلار': 'تهران', 'طلا': 'گرمی'}
    out = []
    groups: dict[frozenset, list] = {}
    for c in cands:
        groups.setdefault(c[1], []).append(c)
    for matched, group in groups.items():
        if len(group) > 1:
            pref = next((prefs[w] for w in matched if w in prefs), None)
            keep = [c for c in group if pref and pref in c[2]]
            group = keep or group
        out.extend(c[0] for c in group)
    order = {t['topic_id']: i for i, t in enumerate(catalog)}
    return sorted(out, key=lambda tid: order[tid])


_UNIT_WORDS = {'روز': 'day', 'هفته': 'week', 'ماه': 'month', 'سال': 'year', 'ساعت': 'hour'}
_NUM_WORDS = {'یک': 1, 'یه': 1, 'دو': 2, 'سه': 3, 'چهار': 4, 'پنج': 5, 'شش': 6, 'شیش': 6,
              'هفت': 7, 'هشت': 8, 'نه': 9, 'ده': 10, 'دوازده': 12}


def heuristic_plan(text: str, catalog: list[dict]) -> dict:
    """plan تقریبی بدون LLM — برای وقتی کلید ندارد یا سهمیه تمام شده."""
    t = (text or '').translate(TO_EN_DIGITS)
    topics = match_topics(t, catalog)
    plan = {'intent': 'latest', 'topics': topics}
    m = re.search(r'(\d+|' + '|'.join(_NUM_WORDS) + r')\s*(روز|هفته|ماه|سال|ساعت)\s*(پیش|قبل|گذشته|اخیر)', t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUM_WORDS[m.group(1)]
        unit = _UNIT_WORDS[m.group(2)]
        spec = {'ago': {'n': n, 'unit': unit}}
        if m.group(3) in ('گذشته', 'اخیر') or re.search(r'روند|تغییر|بیشترین|کمترین|بالاترین|پایین', t):
            plan.update(intent='range', start=spec, end={'today': True})
        else:
            plan.update(intent='point', date=spec)
    elif re.search(r'(?:در|طی|توی|این)\s*(\d+|' + '|'.join(_NUM_WORDS) + r')\s*(روز|هفته|ماه|سال)', t):
        m2 = re.search(r'(?:در|طی|توی|این)\s*(\d+|' + '|'.join(_NUM_WORDS) + r')\s*(روز|هفته|ماه|سال)', t)
        n = int(m2.group(1)) if m2.group(1).isdigit() else _NUM_WORDS[m2.group(1)]
        plan.update(intent='range', start={'ago': {'n': n, 'unit': _UNIT_WORDS[m2.group(2)]}}, end={'today': True})
    elif re.search(r'دیروز', t):
        plan.update(intent='point', date={'ago': {'n': 1, 'unit': 'day'}})
    elif re.search(r'(هفته|ماه|سال)\s*(گذشته|اخیر|پیش)', t):
        unit = _UNIT_WORDS[re.search(r'(هفته|ماه|سال)', t).group(1)]
        plan.update(intent='range', start={'ago': {'n': 1, 'unit': unit}}, end={'today': True})
    am = re.search(r'(\d[\d,]*(?:\.\d+)?)\s*(درهم|دلار|لیر|لیره|گرم|انس|اونس)', t)
    if am and re.search(r'چند|چقدر|تبدیل|میشه|می شود|می‌شود', t):
        plan.update(intent='convert', amount=float(am.group(1).replace(',', '')))
    if plan['intent'] == 'latest' and len(topics) >= 2 and re.search(r'مقایسه|فرق|فاصله|اختلاف', t):
        plan['intent'] = 'compare'
    return plan


def sanitize_plan(plan: dict, catalog: list[dict]) -> dict:
    valid = {t['topic_id'] for t in catalog}
    p = dict(plan or {})
    p['intent'] = p.get('intent') if p.get('intent') in INTENTS else 'unknown'
    tids = []
    for x in p.get('topics') or []:
        try:
            x = int(x)
        except (TypeError, ValueError):
            continue
        if x in valid and x not in tids:
            tids.append(x)
    p['topics'] = tids[:6]
    return p


# ── Execute ────────────────────────────────────────────────
def execute(uid: int, gid: str, plan: dict, catalog: list[dict]) -> dict:
    """plan را روی DB اجرا می‌کند و facts (فقط اعداد واقعی) برمی‌گرداند."""
    labels = {t['topic_id']: t['label'] for t in catalog}
    intent = plan.get('intent')
    tids = plan.get('topics') or []
    facts: dict = {'intent': intent, 'today': today_context(), 'items': [], 'notes': []}
    if not tids:
        facts['notes'].append('no_topic')
        return facts

    if intent == 'point':
        when = resolve_date(plan.get('date'), end_of_day=True)
        if not when:
            facts['notes'].append('bad_date')
            return facts
        facts['asked_date'] = fmt_local(_db_ts(when))
        for tid in tids:
            at = value_at(uid, gid, tid, when)
            now = latest(uid, gid, tid)
            item = {'topic': labels[tid]}
            if not at:
                item['missing'] = True
            else:
                item.update({
                    'value': at['value'], 'at': fmt_local(at['created_at']),
                    'before_data_start': at['before_data'],
                    'gap_days': round(abs((_parse_ts(at['created_at']) - when).total_seconds()) / 86400, 1),
                })
                if now:
                    item.update({'now': now['value'], 'now_at': fmt_local(now['created_at']),
                                 'change_to_now_pct': pct(at['value'], now['value'])})
            facts['items'].append(item)

    elif intent == 'range':
        start = resolve_date(plan.get('start')) or resolve_date({'ago': {'n': 1, 'unit': 'week'}})
        end = resolve_date(plan.get('end'), end_of_day=True) or datetime.now(timezone.utc)
        if start > end:
            start, end = end, start
        facts['period'] = {'from': fmt_local(_db_ts(start)), 'to': fmt_local(_db_ts(end)),
                           'days': round((end - start).total_seconds() / 86400)}
        for tid in tids:
            st = range_stats(uid, gid, tid, start, end)
            item = {'topic': labels[tid]}
            if not st:
                item['missing'] = True
                span = data_span(uid, gid, tid)
                if span:
                    item['data_starts'] = fmt_local(span['first_at'])
            else:
                item.update({
                    'first': st['first'], 'first_at': fmt_local(st['first_at']),
                    'last': st['last'], 'last_at': fmt_local(st['last_at']),
                    'min': st['min'], 'min_at': fmt_local(st['min_at']) if st['min_at'] else None,
                    'max': st['max'], 'max_at': fmt_local(st['max_at']) if st['max_at'] else None,
                    'avg': round(st['avg'], 4), 'change_pct': st['change_pct'], 'samples': st['count'],
                })
            facts['items'].append(item)

    elif intent == 'convert':
        amount = plan.get('amount')
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            amount = None
        for tid in tids[:1]:
            now = latest(uid, gid, tid)
            item = {'topic': labels[tid]}
            if not now or amount is None:
                item['missing'] = True
            else:
                item.update({'amount': amount, 'rate': now['value'], 'at': fmt_local(now['created_at']),
                             'total': amount * now['value']})
            facts['items'].append(item)

    else:   # latest / compare / unknown-with-topic
        for tid in tids:
            now = latest(uid, gid, tid)
            item = {'topic': labels[tid]}
            if not now:
                item['missing'] = True
            else:
                day = range_stats(uid, gid, tid, datetime.now(timezone.utc) - timedelta(days=1),
                                  datetime.now(timezone.utc))
                item.update({'value': now['value'], 'at': fmt_local(now['created_at'])})
                if day:
                    item.update({'day_min': day['min'], 'day_max': day['max'],
                                 'change_24h_pct': day['change_pct']})
            facts['items'].append(item)
        if intent == 'compare' and len(facts['items']) >= 2:
            a, b = facts['items'][0], facts['items'][1]
            if 'value' in a and 'value' in b:
                facts['compare'] = {'a': a['topic'], 'b': b['topic'], 'diff': a['value'] - b['value'],
                                    'diff_pct': pct(b['value'], a['value'])}
    return facts


# ── Fixed-format block (اعداد را خود کد می‌نویسد) ─────────────
def _fa(s: str) -> str:
    return str(s).translate(FA_DIGITS)


def _pct_txt(p: float | None) -> str:
    if p is None:
        return ''
    arrow = '🟢 ▲' if p > 0 else ('🔴 ▼' if p < 0 else '⚪')
    return f'{arrow} {p:+.2f}%'


def _when(d: dict) -> str:
    return f"{_fa(d['jalali_text'])} · {d['gregorian']} · {d['time']}"


def facts_block(facts: dict) -> str:
    """HTML ثابت با اعداد دقیق — مستقل از LLM."""
    import html
    esc = html.escape
    lines: list[str] = []
    intent = facts.get('intent')
    for it in facts.get('items') or []:
        name = f"<b>{esc(it['topic'])}</b>"
        if it.get('missing'):
            extra = f" (داده از {_fa(it['data_starts']['jalali_text'])})" if it.get('data_starts') else ''
            lines.append(f'• {name}: داده‌ای برای این بازه ثبت نشده{extra}')
            continue
        if intent == 'point':
            lines.append(f"• {name}: <b>{fmt_num(it['value'])}</b>")
            lines.append(f"   🕒 {_when(it['at'])}")
            if it.get('before_data_start'):
                lines.append(f"   ⚠️ داده‌های این نرخ از {_fa(it['at']['jalali_text'])} شروع می‌شود؛ این اولین نرخ ثبت‌شده است.")
            elif (it.get('gap_days') or 0) >= 2:
                lines.append(f"   ⚠️ نزدیک‌ترین نرخ ثبت‌شده ({_fa(str(int(it['gap_days'])))} روز فاصله)")
            if it.get('now') is not None:
                lines.append(f"   امروز: {fmt_num(it['now'])}  {_pct_txt(it.get('change_to_now_pct'))}")
        elif intent == 'range':
            lines.append(f"• {name}: {fmt_num(it['first'])} ← {fmt_num(it['last'])}  {_pct_txt(it.get('change_pct'))}")
            lines.append(f"   ⬆️ بیشترین {fmt_num(it['max'])}"
                         + (f" ({_fa(it['max_at']['jalali_text'])})" if it.get('max_at') else ''))
            lines.append(f"   ⬇️ کمترین {fmt_num(it['min'])}"
                         + (f" ({_fa(it['min_at']['jalali_text'])})" if it.get('min_at') else ''))
        elif intent == 'convert':
            lines.append(f"• {fmt_num(it['amount'])} × {name} ({fmt_num(it['rate'])}) = <b>{fmt_num(it['total'])}</b>")
            lines.append(f"   🕒 {_when(it['at'])}")
        else:
            lines.append(f"• {name}: <b>{fmt_num(it['value'])}</b>  {_pct_txt(it.get('change_24h_pct'))}")
            lines.append(f"   🕒 {_when(it['at'])}")
    if facts.get('compare'):
        c = facts['compare']
        lines.append(f"↔️ اختلاف: {fmt_num(c['diff'])}" + (f" ({c['diff_pct']:+.2f}%)" if c.get('diff_pct') is not None else ''))
    header = ''
    if intent == 'range' and facts.get('period'):
        p = facts['period']
        header = f"📊 بازه: {_fa(p['from']['jalali_text'])} تا {_fa(p['to']['jalali_text'])}\n"
    elif intent == 'point' and facts.get('asked_date'):
        header = f"📅 تاریخ پرسیده‌شده: {_fa(facts['asked_date']['jalali_text'])}\n"
    return header + '\n'.join(lines)
