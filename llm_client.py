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


def _gemini(api_key: str, model: str, system: str, user: str, *, json_mode: bool,
            temperature: float = 0.2, max_tokens: int = 700, timeout: int = 25) -> str:
    body = {
        'systemInstruction': {'parts': [{'text': system}]},
        'contents': [{'role': 'user', 'parts': [{'text': user}]}],
        'generationConfig': {
            'temperature': temperature,
            'maxOutputTokens': max_tokens,
            # thinking لازم نیست؛ سریع‌تر و ارزان‌تر (مدل‌هایی که پشتیبانی نکنند نادیده می‌گیرند)
            'thinkingConfig': {'thinkingBudget': 0},
        },
    }
    if json_mode:
        body['generationConfig']['responseMimeType'] = 'application/json'
    try:
        return _post(api_key, model, body, timeout)
    except LLMError as e:
        # بعضی مدل‌ها thinkingConfig را نمی‌پذیرند → یک بار بدون آن
        if 'thinking' in str(e).lower():
            body['generationConfig'].pop('thinkingConfig', None)
            return _post(api_key, model, body, timeout)
        raise


def _post(api_key: str, model: str, body: dict, timeout: int) -> str:
    req = urllib.request.Request(
        GEMINI_URL.format(model=model or DEFAULT_MODEL),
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
        return ''.join(p.get('text', '') for p in parts).strip()
    except (KeyError, IndexError, TypeError):
        raise LLMError(f'empty response: {str(data)[:200]}') from None


_PARSE_SYSTEM = """You convert Persian (Farsi) questions about currency/gold rates into a JSON query plan.
Never answer the question and never invent numbers. Output ONLY a JSON object:
{
  "intent": "latest" | "point" | "range" | "compare" | "convert" | "unknown",
  "topics": [topic_id, ...],
  "date":  DateSpec or null,
  "start": DateSpec or null,
  "end":   DateSpec or null,
  "amount": number or null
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
- intent "convert": "500 درهم چند تومان" → amount=500 and topics=[the matching topic].
- topics MUST be ids from the provided list. Map synonyms: "دلار"/"دلار ایران"/"دلار آزاد" → the Tehran dollar if present (if both Herat and Tehran exist and the user says only "دلار", choose Tehran); "اونس" → انس; "طلا" alone → gram gold if present.
- A Jalali month name without a year means the most recent such date not in the future (today is given).
- If the question is not about rates, use intent "unknown" and topics [].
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
    if not isinstance(plan, dict):
        raise LLMError('plan is not an object')
    return plan


_ANSWER_SYSTEM = """تو دستیار تحلیل نرخ ارز و طلا در یک گروه تلگرامی فارسی‌زبان هستی.
فقط از داده‌های JSON داده‌شده استفاده کن و هیچ عدد، تاریخ یا رویدادی از خودت نساز.
یک پاراگراف کوتاه (۲ تا ۴ جمله) به فارسی روان و محاوره‌ای-رسمی بنویس که به سؤال کاربر جواب بدهد
و روند را تفسیر کند (مثلاً جهت و شدت تغییر، فاصله تا بیشترین/کمترین، مقایسه با امروز).
اگر داده ناقص است یا تاریخ دقیق در دسترس نبود (gap_days یا before_data_start)، صادقانه بگو.
اعداد را با جداکننده‌ی هزارگان و درصدها را با حداکثر دو رقم اعشار بنویس.
توصیه‌ی خرید/فروش یا پیش‌بینی قطعی نده. بدون عنوان، بدون فهرست، بدون markdown، بدون ایموجی."""


def write_answer(api_key: str, model: str, question: str, facts: dict) -> str:
    user = f"سؤال کاربر: {question}\n\nداده‌ها (JSON):\n{json.dumps(facts, ensure_ascii=False)}"
    txt = _gemini(api_key, model, _ANSWER_SYSTEM, user, json_mode=False, temperature=0.4, max_tokens=450)
    return txt.replace('**', '').replace('__', '').strip()


def ping(api_key: str, model: str) -> str:
    return _gemini(api_key, model, 'Reply with: ok', 'ping', json_mode=False, max_tokens=10, timeout=15)
