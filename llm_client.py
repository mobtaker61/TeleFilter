"""رابط LLM برای دستیار نرخ — provider فعلی: Google Gemini (free tier).

دو کار:
  parse_question(...)  → plan (JSON ساختاریافته؛ عدد نمی‌سازد)
  write_answer(...)    → یک پاراگراف فارسی فقط از روی facts محاسبه‌شده
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

logger = logging.getLogger('telefilter.llm')

DEFAULT_MODEL = 'gemini-2.5-flash'
GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'


class LLMError(Exception):
    pass


# کدام شکل درخواست برای هر مدل جواب داده (تا دفعه‌ی بعد مستقیم همان را بفرستیم)
_variant_ok: dict[str, int] = {}


def _variants(system: str, user: str, json_mode: bool, temperature: float, max_tokens: int) -> list[dict]:
    """از کامل به ساده — مدل‌های مختلف Gemini پارامترهای متفاوتی می‌پذیرند:
    0: thinkingBudget=0 (سری 2.5)   1: thinkingLevel=low (سری 3)   2: بدون thinking
    3: حداقلی (system داخل متن کاربر، بدون JSON mode/temperature)."""
    def gen(extra: dict) -> dict:
        g = {'temperature': temperature, 'maxOutputTokens': max_tokens}
        if json_mode:
            g['responseMimeType'] = 'application/json'
        g.update(extra)
        return g
    base = {'systemInstruction': {'parts': [{'text': system}]},
            'contents': [{'role': 'user', 'parts': [{'text': user}]}]}
    return [
        {**base, 'generationConfig': gen({'thinkingConfig': {'thinkingBudget': 0}})},
        {**base, 'generationConfig': gen({'thinkingConfig': {'thinkingLevel': 'low'}})},
        {**base, 'generationConfig': gen({})},
        {'contents': [{'role': 'user', 'parts': [{'text': system + '\n\n' + user}]}],
         'generationConfig': {'maxOutputTokens': max_tokens}},
    ]


def _gemini(api_key: str, model: str, system: str, user: str, *, json_mode: bool,
            temperature: float = 0.2, max_tokens: int = 700, timeout: int = 25,
            allow_empty: bool = False) -> str:
    model = model or DEFAULT_MODEL
    # مدل‌های thinking توکن خروجی را برای فکر کردن هم مصرف می‌کنند → سقف بالاتر
    bodies = _variants(system, user, json_mode, temperature, max(max_tokens, 1024))
    start = _variant_ok.get(model, 0)
    order = [start] + [i for i in range(len(bodies)) if i != start]
    last_err = None
    for i in order:
        try:
            txt = _post(api_key, model, bodies[i], timeout, allow_empty=allow_empty)
            _variant_ok[model] = i
            return txt
        except LLMError as e:
            last_err = e
            s = str(e)
            # فقط خطای «پارامتر نامعتبر» را با شکل دیگر امتحان کن؛ کلید/سهمیه/مدل ناموجود → فوراً
            if not s.startswith('HTTP 400') or 'API key' in s or 'API_KEY' in s:
                raise
            logger.info('gemini variant %d rejected for %s: %s', i, model, s)
    raise last_err


def _post(api_key: str, model: str, body: dict, timeout: int, allow_empty: bool = False) -> str:
    req = urllib.request.Request(
        GEMINI_URL.format(model=model),
        data=json.dumps(body).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'x-goog-api-key': api_key},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode('utf-8')).get('error', {}).get('message', '')
        except Exception:
            msg = ''
        raise LLMError(f'HTTP {e.code}: {msg[:200]}') from None
    except Exception as e:
        raise LLMError(str(e)) from None
    try:
        parts = data['candidates'][0]['content']['parts']
        txt = ''.join(p.get('text', '') for p in parts if not p.get('thought')).strip()
    except (KeyError, IndexError, TypeError):
        txt = ''
    if not txt and not allow_empty:
        reason = ''
        try:
            reason = data['candidates'][0].get('finishReason', '')
        except Exception:
            reason = str(data.get('promptFeedback', ''))[:100]
        raise LLMError(f'empty response ({reason})')
    return txt


_PARSE_SYSTEM = """You convert Persian (Farsi) questions about currency/gold rates into a JSON query plan.
Never answer the question and never invent numbers. Output ONLY a JSON object:
{
  "intent": "latest" | "point" | "range" | "compare" | "convert" | "chart" | "correlate"
            | "alert_set" | "alert_list" | "unknown",
  "topics": [topic_id, ...],
  "date":  DateSpec or null,
  "start": DateSpec or null,
  "end":   DateSpec or null,
  "amount": number or null,
  "direction": "to_toman" | "from_toman" | "cross" | null,
  "target": number or null
}
DateSpec is one of:
  {"ago": {"n": <int>, "unit": "hour"|"day"|"week"|"month"|"year"}}
  {"jalali": [year, month, day]}      (Persian/Shamsi calendar date; do NOT convert it yourself)
  {"gregorian": [year, month, day]}
  {"today": true}
Rules:
- intent "latest": current/now price ("الان دلار چنده").
- intent "point": price at a specific past moment ("۳ ماه پیش", "دیروز", "اول آذر") → fill "date".
- intent "range": trend/min/max/change over a period ("هفته گذشته", "از اول مهر تا الان", "بیشترین قیمت ماه پیش") → fill "start" and "end" (end defaults to {"today": true}).
- intent "compare": compare two topics now (e.g. Herat dollar vs Tehran dollar).
- intent "convert" (all rates are in Toman):
    "500 درهم چند تومان" → amount=500, direction "to_toman", topics=[dirham].
    "10 میلیون تومان چند درهم" → amount=10000000, direction "from_toman", topics=[dirham].
    "100 دلار چند درهم" → amount=100, direction "cross", topics=[dollar, dirham] (source first).
  Expand Persian multipliers: هزار=1e3, میلیون=1e6, میلیارد=1e9.
- intent "chart": the user asks for a chart/graph/نمودار → topics + start/end (default last 1 month).
- intent "correlate": how two or more rates moved RELATIVE TO EACH OTHER (نسبت به هم، همسو، همبستگی،
  رابطه، وقتی طلا بالا رفت دلار چه کرد) → topics (≥2) + start/end (default last 30 days).
- intent "alert_set": "وقتی دلار از ۳۰۰ هزار رد شد خبرم کن" → topics=[one topic], target=300000.
- intent "alert_list": the user wants to see their price alerts.
- topics MUST be ids from the provided list. Map synonyms: "دلار"/"دلار ایران"/"دلار آزاد" → the Tehran dollar if present (if both Herat and Tehran exist and the user says only "دلار", choose Tehran); "اونس" → انس; "طلا" alone → gram gold if present.
- A Jalali month name without a year means the most recent such date not in the future (today is given).
- If the question is not about rates, use intent "unknown" and topics [].
- English names and symbols map to the same topics: dollar/dolar/USD/$ → dollar, dirham/AED → dirham,
  lira/TRY → lira, gold → gram gold, ounce/oz/XAU → gold ounce, herat/tehran → that dollar. "$100" means amount 100 of dollar.
- Several currencies in one question → ONE object with all their ids in "topics" (never an array of objects).
- "وضعیت/روند X در ۱۰ روز (اخیر)" → intent "range" with start {"ago": {"n": 10, "unit": "day"}}.
"""


def parse_question(api_key: str, model: str, question: str, catalog: list[dict], today: dict) -> dict:
    topics_txt = '\n'.join(f"- id={t['topic_id']}: {t['label']}" for t in catalog)
    user = (
        f"Today: {today['gregorian']} (Jalali {today['jalali']}, {today['weekday']}), "
        f"local time {today['time']} (Asia/Dubai).\n"
        f"Available topics:\n{topics_txt}\n\nQuestion: {question}"
    )
    raw = _gemini(api_key, model, _PARSE_SYSTEM, user, json_mode=True, temperature=0.0, max_tokens=300)
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError:
        s, e = raw.find('{'), raw.rfind('}')
        if s < 0 or e <= s:
            raise LLMError(f'bad JSON: {raw[:120]}')
        plan = json.loads(raw[s:e + 1])
    # بعضی مدل‌ها شیء را داخل آرایه برمی‌گردانند: [{...}] یا چند plan → ادغام topics
    if isinstance(plan, list):
        objs = [p for p in plan if isinstance(p, dict)]
        if not objs:
            raise LLMError('plan is not an object')
        merged = dict(objs[0])
        for p in objs[1:]:
            for t in p.get('topics') or []:
                if t not in merged.setdefault('topics', []):
                    merged['topics'].append(t)
        plan = merged
    if not isinstance(plan, dict):
        raise LLMError('plan is not an object')
    return plan


_ANSWER_SYSTEM = """تو دستیار تحلیل نرخ ارز و طلا در یک گروه تلگرامی فارسی‌زبان هستی.
فقط از داده‌های JSON داده‌شده استفاده کن و هیچ عدد، تاریخ یا رویدادی از خودت نساز.
یک پاراگراف کوتاه (۲ تا ۴ جمله) به فارسی روان و محاوره‌ای-رسمی بنویس که به سؤال کاربر جواب بدهد
و روند را تفسیر کند (مثلاً جهت و شدت تغییر، فاصله تا بیشترین/کمترین، مقایسه با امروز).
اگر داده ناقص است یا تاریخ دقیق در دسترس نبود (gap_days یا before_data_start)، صادقانه بگو.
اعداد را با جداکننده‌ی هزارگان و درصدها را با حداکثر دو رقم اعشار بنویس.
توصیه‌ی خرید/فروش یا پیش‌بینی قطعی نده. بدون عنوان، بدون فهرست، بدون markdown، بدون ایموجی.
اگر بخش correlation وجود دارد: روند هر ارز را نسبت به دیگری تفسیر کن — کدام بیشتر رشد/افت کرد،
آیا هم‌جهت حرکت کرده‌اند (ضریب همبستگی بازده‌ها: نزدیک ۱ همسو، نزدیک ۰ بی‌ارتباط، منفی معکوس)،
چند درصد از روزها هم‌جهت بوده‌اند و کدام نوسان بیشتری داشته. ضریب را با زبان ساده توضیح بده.
اگر بخش conversion وجود دارد، فقط یک جمله‌ی کوتاه درباره‌ی نرخ استفاده‌شده و زمانش بنویس."""


def write_answer(api_key: str, model: str, question: str, facts: dict) -> str:
    public = {k: v for k, v in facts.items() if not str(k).startswith('_')}   # داده‌ی خام چارت نه
    user = f"سؤال کاربر: {question}\n\nداده‌ها (JSON):\n{json.dumps(public, ensure_ascii=False)}"
    txt = _gemini(api_key, model, _ANSWER_SYSTEM, user, json_mode=False, temperature=0.4, max_tokens=450)
    return txt.replace('**', '').replace('__', '').strip()


def ping(api_key: str, model: str) -> str:
    # موفقیت = HTTP 200؛ متن خالی (مثلاً همه‌ی توکن‌ها صرف thinking شده) هم قبول است
    return _gemini(api_key, model, 'Reply with: ok', 'ping', json_mode=False, max_tokens=10, timeout=25,
                   allow_empty=True)
