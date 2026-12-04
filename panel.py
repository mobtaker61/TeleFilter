"""
TeleFilter — Multi-user SaaS Panel
python panel.py  →  http://127.0.0.1:5000
"""
import json
import random
import threading
import asyncio
import os
import atexit
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows dev — single process
import hashlib
import hmac
import logging
import time
import sqlite3
import secrets
import webbrowser
from collections import deque
from functools import wraps
from flask import Flask, render_template, render_template_string, jsonify, request, session, redirect, url_for, send_file
from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeInvalidError, PasswordHashInvalidError, FloodWaitError,
)
from telethon.tl.types import MessageService, Channel, Chat, MessageActionTopicCreate
from telethon.utils import get_peer_id

from config_util import (
    normalize_config, empty_config, find_group, new_group_id,
    config_stats, dashboard_stats, group_config_stats,
    parse_value, apply_value_formula, ValueFormulaError,
    get_rates, get_rates_smart, latest_rate, delete_rate, delete_rates_range,
    clean_text as _clean_text,
    aggregate_rate_daily, list_days_in_range,
    latest_two_rates, compute_change,
)
import forwarder as fwd
import api_sources

try:
    from telethon.tl.functions.messages import GetForumTopicsRequest, CreateForumTopicRequest
    from telethon.tl.functions.channels import (
        CreateChannelRequest, GetFullChannelRequest, InviteToChannelRequest,
    )
    from telethon.tl.types import InputChannel
    HAS_FORUM_API = True
    HAS_CREATE_CHANNEL = True
    HAS_FULL_CHANNEL = True
    HAS_INVITE_API = True
except ImportError:
    try:
        from telethon.tl.functions.channels import (
            GetForumTopicsRequest, CreateForumTopicRequest, CreateChannelRequest,
            GetFullChannelRequest, InviteToChannelRequest,
        )
        from telethon.tl.types import InputChannel
        HAS_FORUM_API = True
        HAS_CREATE_CHANNEL = True
        HAS_FULL_CHANNEL = True
        HAS_INVITE_API = True
    except ImportError:
        HAS_FORUM_API = False
        HAS_CREATE_CHANNEL = False
        HAS_FULL_CHANNEL = False
        HAS_INVITE_API = False

# ══════════════════════════════════════════════════════════
#  Paths
# ══════════════════════════════════════════════════════════
BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
MASTER_CFG_PATH = os.path.join(BASE_DIR, 'master_config.json')
USERS_DIR       = os.path.join(BASE_DIR, 'data', 'users')
DB_PATH         = os.path.join(BASE_DIR, 'data', 'users.db')

os.makedirs(USERS_DIR, exist_ok=True)

# ══════════════════════════════════════════════════════════
#  Master config  (api_id, api_hash, bot_token, ...)
# ══════════════════════════════════════════════════════════
def load_master() -> dict:
    try:
        with open(MASTER_CFG_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}

def save_master(data: dict):
    with open(MASTER_CFG_PATH, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def master_ready() -> bool:
    m = load_master()
    return bool(m.get('bot_token') and m.get('bot_username'))

def master_api_ready() -> bool:
    m = load_master()
    return bool(m.get('api_id') and m.get('api_hash'))

# ══════════════════════════════════════════════════════════
#  Flask app  (secret_key از master config می‌آید)
# ══════════════════════════════════════════════════════════
app = Flask(__name__, static_folder='static', static_url_path='/static')

def _get_secret_key() -> str:
    m = load_master()
    if not m.get('secret_key'):
        m['secret_key'] = secrets.token_hex(32)
        save_master(m)
    return m['secret_key']

app.secret_key = _get_secret_key()


@app.context_processor
def _static_versioning():
    """asset_v('panel.js') → mtime فایل؛ بعد از هر دپلوی مرورگر نسخهٔ جدید را می‌گیرد."""
    def asset_v(name: str) -> str:
        try:
            return str(int(os.path.getmtime(os.path.join(BASE_DIR, 'static', name))))
        except OSError:
            return '0'
    return {'asset_v': asset_v}

# ══════════════════════════════════════════════════════════
#  Database
# ══════════════════════════════════════════════════════════
def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def _init_db():
    with _db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS users (
            tg_id       INTEGER PRIMARY KEY,
            username    TEXT DEFAULT '',
            first_name  TEXT DEFAULT '',
            last_name   TEXT DEFAULT '',
            photo_url   TEXT DEFAULT '',
            phone       TEXT DEFAULT '',
            is_approved INTEGER DEFAULT 0,
            is_admin    INTEGER DEFAULT 0,
            public_token TEXT DEFAULT '',
            created_at  TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        cols = {r[1] for r in c.execute('PRAGMA table_info(users)').fetchall()}
        if 'phone' not in cols:
            c.execute('ALTER TABLE users ADD COLUMN phone TEXT DEFAULT ""')
        if 'public_token' not in cols:
            c.execute('ALTER TABLE users ADD COLUMN public_token TEXT DEFAULT ""')
        c.execute('CREATE INDEX IF NOT EXISTS idx_users_public_token ON users(public_token)')
        c.commit()

_init_db()

def db_save_phone(tg_id: int, phone: str):
    with _db() as c:
        c.execute('UPDATE users SET phone=? WHERE tg_id=?', (phone.strip(), tg_id))
        c.commit()


def db_get_or_create_public_token(tg_id: int) -> str:
    """توکن پابلیک کاربر — اگر نباشد، یکی تولید و ذخیره می‌کند."""
    with _db() as c:
        row = c.execute('SELECT public_token FROM users WHERE tg_id=?', (tg_id,)).fetchone()
        if row and row['public_token']:
            return row['public_token']
        import secrets
        tok = secrets.token_urlsafe(16)
        c.execute('UPDATE users SET public_token=? WHERE tg_id=?', (tok, tg_id))
        c.commit()
        return tok


def db_rotate_public_token(tg_id: int) -> str:
    """ساخت توکن جدید — لینک قبلی نامعتبر می‌شود."""
    import secrets
    tok = secrets.token_urlsafe(16)
    with _db() as c:
        c.execute('UPDATE users SET public_token=? WHERE tg_id=?', (tok, tg_id))
        c.commit()
    return tok


def db_user_by_public_token(token: str) -> dict | None:
    if not token:
        return None
    with _db() as c:
        row = c.execute('SELECT * FROM users WHERE public_token=?', (token,)).fetchone()
        return dict(row) if row else None

def _mask_phone(phone: str) -> str:
    p = phone.strip()
    if len(p) < 6:
        return '***'
    return p[:3] + '***' + p[-4:]

def db_get_user(tg_id: int) -> dict | None:
    with _db() as c:
        row = c.execute('SELECT * FROM users WHERE tg_id=?', (tg_id,)).fetchone()
        return dict(row) if row else None

def db_upsert_user(d: dict):
    with _db() as c:
        c.execute('''INSERT INTO users (tg_id,username,first_name,last_name,photo_url)
            VALUES (:tg_id,:username,:first_name,:last_name,:photo_url)
            ON CONFLICT(tg_id) DO UPDATE SET
                username=excluded.username, first_name=excluded.first_name,
                last_name=excluded.last_name, photo_url=excluded.photo_url''', d)
        c.commit()

def db_count_users() -> int:
    with _db() as c:
        return c.execute('SELECT COUNT(*) FROM users').fetchone()[0]

def db_all_users() -> list:
    with _db() as c:
        return [dict(r) for r in c.execute('SELECT * FROM users ORDER BY created_at').fetchall()]

def db_set_approval(tg_id: int, approved: bool, admin: bool = False):
    with _db() as c:
        c.execute('UPDATE users SET is_approved=?, is_admin=? WHERE tg_id=?',
                  (int(approved), int(admin), tg_id))
        c.commit()

def db_delete_user(tg_id: int):
    with _db() as c:
        c.execute('DELETE FROM users WHERE tg_id=?', (tg_id,))
        c.commit()

# ══════════════════════════════════════════════════════════
#  Per-user paths & config
# ══════════════════════════════════════════════════════════
def user_dir(tg_id: int) -> str:
    d = os.path.join(USERS_DIR, str(tg_id))
    os.makedirs(d, exist_ok=True)
    return d

def user_config_path(tg_id: int) -> str:
    return os.path.join(user_dir(tg_id), 'config.json')

PANEL_SESSION = 'panel'
LEGACY_SESSIONS = ('telefilter', 'fwd')

def user_session_path(tg_id: int, kind: str = PANEL_SESSION) -> str:
    """مسیر پایه session (بدون پسوند) — Telethon خودش .session اضافه می‌کند."""
    return os.path.join(user_dir(tg_id), kind)

def _session_file(uid: int, kind: str = PANEL_SESSION) -> str:
    return user_session_path(uid, kind) + '.session'

def _migrate_legacy_session(uid: int):
    """اگر فقط session قدیمی موجود است، آن را به panel.session منتقل می‌کند."""
    import shutil
    panel = _session_file(uid, PANEL_SESSION)
    if os.path.exists(panel):
        return
    for kind in LEGACY_SESSIONS:
        legacy = _session_file(uid, kind)
        if os.path.exists(legacy):
            try:
                shutil.copy2(legacy, panel)
            except Exception:
                pass
            return

def session_on_disk(uid: int) -> bool:
    _migrate_legacy_session(uid)
    return os.path.exists(_session_file(uid, PANEL_SESSION))

def _apply_master_api(cfg: dict) -> dict:
    m = load_master()
    cfg['api_id']   = str(m.get('api_id',   cfg.get('api_id', '')))
    cfg['api_hash'] = str(m.get('api_hash', cfg.get('api_hash', '')))
    return cfg

def load_user_config(tg_id: int) -> dict:
    try:
        with open(user_config_path(tg_id), 'r', encoding='utf-8') as f:
            cfg = normalize_config(json.load(f))
    except Exception:
        cfg = empty_config()
    return _apply_master_api(cfg)

def save_user_config(tg_id: int, data: dict):
    cfg = _apply_master_api(normalize_config(data))
    with open(user_config_path(tg_id), 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

# اتصال‌های API جدا از config.json نگه داشته می‌شوند تا کلید در /api/config برنگردد
# و ذخیره‌ی تاپیک‌ها (که فقط groups را می‌فرستد) آن‌ها را پاک نکند.
def api_connections_path(tg_id: int) -> str:
    return os.path.join(user_dir(tg_id), 'api_connections.json')

def load_api_connections(tg_id: int) -> list[dict]:
    try:
        with open(api_connections_path(tg_id), 'r', encoding='utf-8') as f:
            return [api_sources.norm_connection(c) for c in (json.load(f) or []) if c.get('id')]
    except Exception:
        return []

def save_api_connections(tg_id: int, conns: list[dict]):
    with open(api_connections_path(tg_id), 'w', encoding='utf-8') as f:
        json.dump([api_sources.norm_connection(c) for c in conns], f, ensure_ascii=False, indent=2)

def forwarder_config(tg_id: int) -> dict:
    """config کاربر + اتصال‌های API — فقط برای فورواردر، نه پاسخ HTTP."""
    cfg = load_user_config(tg_id)
    cfg['api_connections'] = load_api_connections(tg_id)
    return cfg

def initialize_user_config(tg_id: int) -> dict:
    user_dir(tg_id)
    cfg = load_user_config(tg_id)
    save_user_config(tg_id, cfg)
    return cfg

def user_api_credentials(uid: int) -> tuple[str, str]:
    m = load_master()
    return str(m.get('api_id', '')), str(m.get('api_hash', ''))

# ══════════════════════════════════════════════════════════
#  Telegram Login Widget verification
# ══════════════════════════════════════════════════════════
def verify_tg_auth(data: dict) -> bool:
    bot_token = load_master().get('bot_token', '')
    if not bot_token:
        return False
    received = data.get('hash', '')
    check    = {k: v for k, v in data.items() if k != 'hash'}
    string   = '\n'.join(f'{k}={v}' for k, v in sorted(check.items()))
    key      = hashlib.sha256(bot_token.encode()).digest()
    expected = hmac.new(key, string.encode(), hashlib.sha256).hexdigest()
    if expected != received:
        return False
    if time.time() - int(data.get('auth_date', 0)) > 86400:
        return False
    return True

# ══════════════════════════════════════════════════════════
#  Auth helpers
# ══════════════════════════════════════════════════════════
def cur_uid() -> int | None:
    return session.get('tg_id')

def login_required(f):
    @wraps(f)
    def dec(*a, **kw):
        if not cur_uid():
            return (jsonify({'error': 'not_logged_in'}), 401) if request.is_json \
                   else redirect(url_for('login_page'))
        return f(*a, **kw)
    return dec

def admin_required(f):
    @wraps(f)
    def dec(*a, **kw):
        uid = cur_uid()
        if not uid:
            return redirect(url_for('login_page'))
        u = db_get_user(uid)
        if not u or not u['is_admin']:
            return jsonify({'error': 'admin only'}), 403
        return f(*a, **kw)
    return dec

# ══════════════════════════════════════════════════════════
#  Forwarder (in-process via forwarder.py)
# ══════════════════════════════════════════════════════════
_fwd_logs: dict[int, deque] = {}
_fwd_active: dict[int, bool] = {}


def _logs(uid: int) -> deque:
    if uid not in _fwd_logs:
        _fwd_logs[uid] = deque(maxlen=300)
    return _fwd_logs[uid]


def _log_msg(uid: int, msg: str):
    _logs(uid).append(f"{time.strftime('%H:%M:%S')} {msg}")


class _PanelLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            return
        # محدود می‌کنیم به لاگ‌های مربوط به یک کاربر [uid]
        import re
        m = re.match(r'^\[(\d+)\]', record.getMessage())
        if not m:
            return
        try:
            uid = int(m.group(1))
        except ValueError:
            return
        _logs(uid).append(f"{time.strftime('%H:%M:%S')} {record.getMessage()}")


_panel_log = logging.getLogger('telefilter.forwarder')
_panel_log.setLevel(logging.INFO)
_panel_log.addHandler(_PanelLogHandler())
# لاگ‌های ماژول chart (خطا/هشدار) هم به لاگ خود کاربر منتقل می‌شود
_charts_log = logging.getLogger('telefilter.charts')
_charts_log.setLevel(logging.INFO)
_charts_log.addHandler(_PanelLogHandler())


def fwd_status(uid: int) -> str:
    if not _fwd_active.get(uid):
        return 'stopped'
    return fwd.status(uid)


def needs_telethon_login(uid: int) -> bool:
    return not session_on_disk(uid)


def rebuild_forwarder(uid: int) -> bool:
    """routes را از روی config می‌سازد و handler را نصب می‌کند."""
    if not session_on_disk(uid):
        _log_msg(uid, '— forwarder skipped: no session —')
        return False
    api_id, api_hash = user_api_credentials(uid)
    if not api_id or not api_hash:
        _log_msg(uid, '— forwarder skipped: master API not set —')
        return False
    c = ensure_client(uid)
    if not c:
        _log_msg(uid, '— forwarder skipped: client not connected —')
        return False
    cfg = forwarder_config(uid)
    try:
        tg_run(fwd.rebuild_and_install(uid, c, cfg), timeout=60)
        _fwd_active[uid] = True
        st = fwd.stats(uid)
        _log_msg(uid, f"routes built: {st['routes']} routes, {st['targets']} targets")
        return True
    except Exception as e:
        _log_msg(uid, f"rebuild failed: {e}")
        return False


def stop_forwarder(uid: int):
    c = _tg_clients.get(uid)
    if c:
        try:
            fwd.uninstall_handler(uid, c)
        except Exception:
            pass
    fwd.clear_routes(uid)
    _fwd_active[uid] = False
    _log_msg(uid, '— forwarder stopped —')


def auto_start_fwd(uid: int):
    """به‌صورت idempotent: routes را بازسازی و handler را نصب می‌کند."""
    user = db_get_user(uid)
    if not user or not user['is_approved']:
        return
    # اگر forwarder در حال اجراست، فقط مطمئن شو client وصل است
    if _fwd_active.get(uid):
        c = _tg_clients.get(uid)
        if c is not None:
            try:
                if c.is_connected():
                    return
            except Exception:
                pass
    rebuild_forwarder(uid)


def _auto_start_all():
    for u in db_all_users():
        if u['is_approved']:
            try:
                auto_start_fwd(u['tg_id'])
            except Exception as e:
                print(f'[boot:{u["tg_id"]}] {e}')


def _fwd_watchdog():
    """هر ۳۰ ثانیه چک می‌کند client وصل است و handler نصب است؛ در غیر این‌صورت reconnect/reinstall."""
    while True:
        time.sleep(30)
        for u in db_all_users():
            if not u['is_approved']:
                continue
            uid = u['tg_id']
            if not session_on_disk(uid):
                continue
            try:
                c = _tg_clients.get(uid)
                connected = False
                if c is not None:
                    try:
                        connected = bool(c.is_connected())
                    except Exception:
                        connected = False
                if not connected or fwd.status(uid) == 'idle' or not _fwd_active.get(uid):
                    auto_start_fwd(uid)
            except Exception as e:
                print(f'[watchdog:{uid}] {e}')


_fwd_lock_handle = None


def _is_forwarder_leader() -> bool:
    """فقط یک worker/process (gunicorn) اجازه اجرای Telethon forwarder دارد."""
    global _fwd_lock_handle
    if fcntl is None:
        return True
    lock_path = os.path.join(BASE_DIR, 'data', '.forwarder.lock')
    try:
        fh = open(lock_path, 'w')
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            fh.close()
        except Exception:
            pass
        return False
    _fwd_lock_handle = fh
    return True


if _is_forwarder_leader():
    threading.Thread(
        target=lambda: (time.sleep(4), _auto_start_all()),
        daemon=True, name='fwd-boot'
    ).start()
    threading.Thread(target=_fwd_watchdog, daemon=True, name='fwd-watchdog').start()
else:
    print('[TeleFilter] forwarder disabled in this worker (not leader)')


def stop_fwd(uid: int):
    stop_forwarder(uid)


def stop_all():
    for uid in list(_fwd_active):
        stop_forwarder(uid)


atexit.register(stop_all)

# ══════════════════════════════════════════════════════════
#  Per-user Telethon clients
# ══════════════════════════════════════════════════════════
_tg_loop     = asyncio.new_event_loop()
_tg_clients:   dict[int, TelegramClient | None] = {}
_tg_connected: dict[int, bool]                  = {}
_tg_auth:      dict[int, dict]                  = {}
_qr_state:     dict[int, dict]                  = {}

threading.Thread(target=_tg_loop.run_forever, daemon=True, name='tg-loop').start()

def tg_run(coro, timeout: int = 30):
    return asyncio.run_coroutine_threadsafe(coro, _tg_loop).result(timeout=timeout)

def _make_client(uid: int) -> TelegramClient | None:
    api_id, api_hash = user_api_credentials(uid)
    if not api_id or not api_hash:
        return None
    old = _tg_clients.get(uid)
    if old:
        try:
            fwd.uninstall_handler(uid, old)
        except Exception:
            pass
        try: asyncio.run_coroutine_threadsafe(old.disconnect(), _tg_loop).result(timeout=5)
        except Exception: pass
    _migrate_legacy_session(uid)
    client = TelegramClient(user_session_path(uid, PANEL_SESSION), int(api_id), api_hash, loop=_tg_loop)
    _tg_clients[uid]   = client
    _tg_connected[uid] = False
    if uid not in _tg_auth:
        _tg_auth[uid] = {'phase': 'idle', 'phone': None, 'phone_code_hash': None}
    return client

async def _client_connect(uid: int) -> TelegramClient | None:
    if not master_api_ready():
        return None
    if uid not in _tg_clients:
        _make_client(uid)
    c = _tg_clients.get(uid)
    if not c:
        return None
    if not c.is_connected():
        await c.connect()
    return c

async def _connect(uid: int):
    c = _tg_clients.get(uid)
    if not c:
        return
    try:
        if not c.is_connected():
            await c.connect()
        ok = await c.is_user_authorized()
        _tg_connected[uid] = ok
        if ok:
            _tg_auth[uid]['phase'] = 'done'
            if not _fwd_active.get(uid):
                try:
                    cfg = forwarder_config(uid)
                    await fwd.rebuild_and_install(uid, c, cfg)
                    _fwd_active[uid] = True
                    _log_msg(uid, f"forwarder online ({fwd.stats(uid)['routes']} routes)")
                except Exception as e:
                    _log_msg(uid, f"forwarder install failed: {e}")
                    print(f'[TG:{uid}] forwarder install: {e}')
    except Exception as e:
        _tg_connected[uid] = False
        print(f'[TG:{uid}] {e}')

async def _telegram_ready_async(uid: int) -> bool:
    if not master_api_ready() or not session_on_disk(uid):
        _tg_connected[uid] = False
        return False
    if uid not in _tg_clients:
        _make_client(uid)
    c = _tg_clients.get(uid)
    if not c:
        return False
    await _connect(uid)
    return _tg_connected.get(uid, False)

def disconnect_tg_client(uid: int):
    old = _tg_clients.pop(uid, None)
    if old:
        try:
            fwd.uninstall_handler(uid, old)
        except Exception:
            pass
        try:
            asyncio.run_coroutine_threadsafe(old.disconnect(), _tg_loop).result(timeout=8)
        except Exception:
            pass
    _tg_connected[uid] = False
    _fwd_active[uid] = False


def reset_tg_client(uid: int) -> TelegramClient | None:
    disconnect_tg_client(uid)
    return ensure_client(uid)

def ensure_client(uid: int) -> TelegramClient | None:
    if not master_api_ready() or not session_on_disk(uid):
        return None
    try:
        if tg_run(_telegram_ready_async(uid), timeout=25):
            return _tg_clients.get(uid)
    except Exception as e:
        print(f'[TG:{uid}] ensure_client: {e}')
    return None

def tg_ok(uid: int) -> bool:
    try:
        return tg_run(_telegram_ready_async(uid), timeout=25)
    except Exception:
        return False

# ══════════════════════════════════════════════════════════
#  Routes — Setup (اولین اجرا)
# ══════════════════════════════════════════════════════════
@app.route('/setup', methods=['GET'])
def setup_page():
    if master_ready():
        return redirect(url_for('login_page'))
    return render_template('setup.html')

@app.route('/setup', methods=['POST'])
def do_setup():
    # فقط در اولین اجرا — پس از setup، بازنویسی bot_token/API از این مسیر ممنوع است
    if master_ready():
        return jsonify({'error': 'setup already done'}), 403
    d = request.get_json() or {}
    required = ('api_id', 'api_hash', 'bot_token', 'bot_username')
    if not all(d.get(k) for k in required):
        return jsonify({'error': 'API و Bot الزامی‌اند'}), 400
    m = load_master()
    m.update({k: d[k] for k in required})
    if not m.get('secret_key'):
        m['secret_key'] = secrets.token_hex(32)
    save_master(m)
    app.secret_key = m['secret_key']
    return jsonify({'ok': True})

# ══════════════════════════════════════════════════════════
#  Routes — Login
# ══════════════════════════════════════════════════════════
@app.route('/login')
def login_page():
    if not master_ready():
        return redirect(url_for('setup_page'))
    if cur_uid():
        return redirect(url_for('index'))
    m = load_master()
    return render_template('login.html', bot_username=m.get('bot_username',''))

@app.route('/auth/telegram', methods=['POST'])
def auth_telegram():
    if not master_ready():
        return jsonify({'error': 'setup not done'}), 503
    data = request.get_json() or {}
    if not verify_tg_auth(data):
        return jsonify({'error': 'تأیید هویت ناموفق — داده‌های تلگرام معتبر نیست'}), 401

    uid  = int(data['id'])
    db_upsert_user({
        'tg_id':      uid,
        'username':   data.get('username',  ''),
        'first_name': data.get('first_name',''),
        'last_name':  data.get('last_name', ''),
        'photo_url':  data.get('photo_url', ''),
    })

    # اولین کاربر → ادمین و تأیید شده
    if db_count_users() == 1:
        db_set_approval(uid, approved=True, admin=True)

    user = db_get_user(uid)
    session['tg_id']      = uid
    session['first_name'] = user['first_name']
    session['photo_url']  = user['photo_url']

    # اگر کاربر approved است، client را lazy init کن
    if user['is_approved']:
        initialize_user_config(uid)
        ensure_client(uid)
        auto_start_fwd(uid)

    return jsonify({
        'ok': True,
        'approved': bool(user['is_approved']),
        'needs_api': not master_api_ready(),
        'needs_telethon': needs_telethon_login(uid),
    })

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login_page'))

# ══════════════════════════════════════════════════════════
#  Routes — Main App
# ══════════════════════════════════════════════════════════
@app.route('/')
@login_required
def index():
    if not master_ready():
        return redirect(url_for('setup_page'))
    user = db_get_user(cur_uid())
    if not user or not user['is_approved']:
        return render_template('pending.html', user=user)
    uid = cur_uid()
    initialize_user_config(uid)
    auto_start_fwd(uid)
    return render_template('index.html', user=user, master_api=master_api_ready())

# ══════════════════════════════════════════════════════════
#  Routes — API: Config
# ══════════════════════════════════════════════════════════
@app.route('/api/config', methods=['GET'])
@login_required
def get_config():
    return jsonify(load_user_config(cur_uid()))

@app.route('/api/config', methods=['POST'])
@login_required
def update_config():
    uid  = cur_uid()
    data = request.get_json()
    save_user_config(uid, data)
    # rebuild حتماً (حتی اگر فعال است) — چون sources عوض شده‌اند
    rebuild_forwarder(uid)
    return jsonify({
        'ok': True,
        'restarted': True,
        'status': fwd_status(uid),
        **fwd.stats(uid),
    })

# ══════════════════════════════════════════════════════════
#  Routes — API: اتصال‌های API و تست سورس API
# ══════════════════════════════════════════════════════════
def _api_connections_public(uid: int) -> list[dict]:
    """فهرست اتصال‌ها با کلید پوشیده + تخمین درخواست در ساعت از روی سورس‌ها."""
    intervals: dict[str, list[int]] = {}
    for g in load_user_config(uid).get('groups') or []:
        for t in g.get('topics') or []:
            for s in t.get('sources') or []:
                if s.get('type') == 'api' and s.get('enabled', True):
                    intervals.setdefault(s.get('connection', ''), []).append(int(t.get('check_interval') or 0))
    out = []
    for c in load_api_connections(uid):
        row = {k: v for k, v in c.items() if k != 'api_key'}
        row['api_key_masked'] = api_sources.mask_key(c['api_key'])
        row['sources'] = len(intervals.get(c['id'], []))
        row['estimated_hourly'] = api_sources.estimate_hourly(intervals.get(c['id'], []))
        out.append(row)
    return out


@app.route('/api/api_connections', methods=['GET'])
@login_required
def api_connections_list():
    presets = {k: {kk: vv for kk, vv in p.items()} for k, p in api_sources.PRESETS.items()}
    return jsonify({'connections': _api_connections_public(cur_uid()), 'presets': presets,
                    'default_poll_minutes': api_sources.DEFAULT_POLL_MINUTES})


@app.route('/api/api_connections', methods=['POST'])
@login_required
def api_connections_save():
    """افزودن/ویرایش اتصال. کلید خالی در ویرایش = حفظ کلید قبلی."""
    uid = cur_uid()
    data = request.get_json() or {}
    conns = load_api_connections(uid)
    cid = str(data.get('id') or '').strip()
    existing = next((c for c in conns if c['id'] == cid), None) if cid else None
    row = {
        'id': cid or new_group_id(),
        'name': (data.get('name') or '').strip(),
        'provider': data.get('provider') or 'custom',
        'base_url': (data.get('base_url') or '').strip(),
        'auth_header': (data.get('auth_header') or '').strip(),
        'api_key': (data.get('api_key') or '').strip() or (existing or {}).get('api_key', ''),
        'hourly_limit': data.get('hourly_limit'),
    }
    row = api_sources.norm_connection(row)
    if not row['base_url']:
        return jsonify({'ok': False, 'msg': 'آدرس پایه (base URL) لازم است'}), 400
    if existing:
        conns = [row if c['id'] == cid else c for c in conns]
    else:
        conns.append(row)
    save_api_connections(uid, conns)
    rebuild_forwarder(uid)
    return jsonify({'ok': True, 'id': row['id'], 'connections': _api_connections_public(uid)})


@app.route('/api/api_connections/<conn_id>', methods=['DELETE'])
@login_required
def api_connections_delete(conn_id: str):
    uid = cur_uid()
    conns = [c for c in load_api_connections(uid) if c['id'] != conn_id]
    save_api_connections(uid, conns)
    rebuild_forwarder(uid)
    return jsonify({'ok': True, 'connections': _api_connections_public(uid)})


@app.route('/api/api_sources/test', methods=['POST'])
@login_required
def api_source_test():
    """یک بار API را صدا می‌زند و عدد/زمان/JSON خام را برمی‌گرداند (از سهمیه کم می‌شود)."""
    uid = cur_uid()
    data = request.get_json() or {}
    conn = next((c for c in load_api_connections(uid) if c['id'] == data.get('connection')), None)
    if not conn:
        return jsonify({'ok': False, 'msg': 'اتصال API انتخاب نشده یا پیدا نشد'}), 400
    src = {k: data.get(k, '') for k in ('endpoint', 'value_path', 'time_path')}
    formula = (data.get('value_formula') or '').strip()
    try:
        value, when, raw = asyncio.run(api_sources.fetch_value(conn, src))
    except api_sources.ApiSourceError as e:
        return jsonify({'ok': False, 'msg': str(e)})
    except Exception as e:
        _charts_log.error("[%s] api test failed: %s", uid, e, exc_info=True)
        return jsonify({'ok': False, 'msg': f'خطای غیرمنتظره: {type(e).__name__}'})
    raw_value = value
    if formula:
        try:
            value = apply_value_formula(value, formula)
        except ValueFormulaError as e:
            return jsonify({'ok': False, 'msg': str(e), 'raw_value': raw_value})
    raw_txt = json.dumps(raw, ensure_ascii=False)
    return jsonify({
        'ok': True, 'value': value, 'raw_value': raw_value,
        'time': when.isoformat(), 'raw': raw_txt[:1500],
    })


@app.route('/api/status')
@login_required
def get_status():
    uid = cur_uid()
    ensure_client(uid)
    user = db_get_user(uid)
    cfg = load_user_config(uid)
    cstats = config_stats(cfg)
    return jsonify({
        'connected':        tg_ok(uid),
        'sources_configured': cstats.get('sources', 0),
        'panel_ready':      tg_ok(uid),
        'has_client':       _tg_clients.get(uid) is not None,
        'has_forum_api':    HAS_FORUM_API,
        'auth_phase':       _tg_auth.get(uid, {}).get('phase', 'idle'),
        'bot':              fwd_status(uid),
        'auto_forwarder':   True,
        'has_session':      session_on_disk(uid),
        'needs_api':        not master_api_ready(),
        'needs_telethon':   needs_telethon_login(uid),
        'is_admin':         bool(user and user.get('is_admin')),
        'onboarding_done':  master_api_ready() and session_on_disk(uid),
    })

# ══════════════════════════════════════════════════════════
#  Routes — API: Forwarder
# ══════════════════════════════════════════════════════════
@app.route('/api/forwarder/start', methods=['POST'])
@login_required
def fwd_start():
    uid = cur_uid()
    rebuild_forwarder(uid)
    return jsonify({'ok': True, 'status': fwd_status(uid), **fwd.stats(uid)})

@app.route('/api/forwarder/stop', methods=['POST'])
@login_required
def fwd_stop():
    uid = cur_uid()
    stop_forwarder(uid)
    return jsonify({'ok': True, 'status': fwd_status(uid)})

@app.route('/api/forwarder/restart', methods=['POST'])
@login_required
def fwd_restart():
    uid = cur_uid()
    rebuild_forwarder(uid)
    return jsonify({'ok': True, 'status': fwd_status(uid), **fwd.stats(uid)})

@app.route('/api/forwarder/refresh', methods=['POST'])
@login_required
def fwd_refresh():
    """خالی کردن صف + ری‌استارت فورواردر + پردازش آخرین پیام هر سورس."""
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'ok': False, 'msg': 'اتصال تلگرام برقرار نیست'}), 503
    cfg = forwarder_config(uid)
    try:
        info = tg_run(fwd.refresh_forwarder(uid, c, cfg), timeout=60)
    except Exception as e:
        _log_msg(uid, f"refresh failed: {e}")
        return jsonify({'ok': False, 'msg': str(e)}), 500
    _fwd_active[uid] = True
    return jsonify({'ok': True, 'status': fwd_status(uid), **info, **fwd.stats(uid)})

@app.route('/api/forwarder/logs')
@login_required
def fwd_logs():
    uid = cur_uid()
    n   = int(request.args.get('n', 80))
    return jsonify({
        'logs': list(_logs(uid))[-n:],
        'status': fwd_status(uid),
        **fwd.stats(uid),
    })

@app.route('/api/parse_value/test', methods=['POST'])
@login_required
def api_parse_value_test():
    """تست regex استخراج عدد روی متن نمونه؛ پشتیبانی از clean_text و فرمول."""
    data = request.get_json() or {}
    text = data.get('text', '') or ''
    regex = data.get('regex', '') or ''
    do_clean = bool(data.get('clean', False))
    formula = (data.get('value_formula') or '').strip()
    cleaned = _clean_text(text) if do_clean else text
    value, raw = parse_value(cleaned, regex or None)
    resp = {'cleaned': cleaned if do_clean else None}
    if value is None:
        resp.update({'ok': False, 'msg': 'عددی استخراج نشد'})
    else:
        raw_value = value
        if formula:
            try:
                value = apply_value_formula(value, formula)
            except ValueFormulaError as e:
                resp.update({'ok': False, 'msg': str(e), 'raw_value': raw_value, 'raw': raw})
                return jsonify(resp)
        resp.update({'ok': True, 'value': value, 'raw_value': raw_value, 'raw': raw})
    return jsonify(resp)


@app.route('/api/charts/<group_id>/<int:topic_id>/data')
@login_required
def api_chart_data(group_id: str, topic_id: int):
    """تاریخچهٔ نرخ‌ها برای نمودار interactive در پنل.
    تا ۷ روز: ردیف‌های خام (نقاط ریز).
    بیش از ۷ روز: aggregation روزانه + روز جاری ریز.
    """
    uid = cur_uid()
    hours = int(request.args.get('hours', 168))
    hours = max(1, min(hours, 24 * 180))
    result = get_rates_smart(uid, group_id, topic_id, since_hours=hours)
    cfg = load_user_config(uid)
    g = find_group(cfg, group_id) or {}
    topic_name = ''
    chart_label = ''
    for t in g.get('topics') or []:
        if int(t.get('topic_id') or 0) == int(topic_id):
            topic_name = t.get('name', '') or ''
            chart_label = t.get('chart_label', '') or ''
            break
    last = latest_rate(uid, group_id, topic_id)
    return jsonify({
        'ok': True,
        'group_id': group_id,
        'topic_id': topic_id,
        'topic_name': topic_name,
        'chart_label': chart_label,
        'group_title': g.get('title', ''),
        'rates': result['rates'],
        'mode': result['mode'],
        'latest': last,
        'count': result['count'],
        'hours': hours,
    })


@app.route('/api/charts/<group_id>/<int:topic_id>/rate/<int:rate_id>', methods=['DELETE'])
@login_required
def api_chart_delete_rate(group_id: str, topic_id: int, rate_id: int):
    uid = cur_uid()
    ok = delete_rate(uid, group_id, topic_id, rate_id)
    if not ok:
        return jsonify({'ok': False, 'msg': 'ردیف یافت نشد'}), 404
    return jsonify({'ok': True})


@app.route('/api/charts/<group_id>/<int:topic_id>/rates_bulk', methods=['POST'])
@login_required
def api_chart_bulk_delete_rates(group_id: str, topic_id: int):
    """حذف outlier ها: مقادیر کوچک‌تر از min یا بزرگ‌تر از max."""
    uid = cur_uid()
    data = request.get_json() or {}
    min_v = data.get('min')
    max_v = data.get('max')
    try:
        min_v = float(min_v) if min_v not in (None, '') else None
        max_v = float(max_v) if max_v not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': 'مقدار نامعتبر'}), 400
    n = delete_rates_range(uid, group_id, topic_id, min_v, max_v)
    return jsonify({'ok': True, 'deleted': n})


@app.route('/chart/<group_id>/<int:topic_id>')
@login_required
def chart_page(group_id: str, topic_id: int):
    return render_template('chart.html', group_id=group_id, topic_id=topic_id)


# ══════════════════════════════════════════════════════════
#  Public chart sharing (no login required)
# ══════════════════════════════════════════════════════════
@app.route('/api/me/public_token')
@login_required
def api_me_public_token():
    uid = cur_uid()
    tok = db_get_or_create_public_token(uid)
    return jsonify({'token': tok, 'url': url_for('public_charts_page', token=tok, _external=False)})


@app.route('/api/me/public_token/rotate', methods=['POST'])
@login_required
def api_me_rotate_public_token():
    uid = cur_uid()
    tok = db_rotate_public_token(uid)
    return jsonify({'token': tok, 'url': url_for('public_charts_page', token=tok, _external=False)})


@app.route('/p/<token>')
def public_charts_page(token: str):
    u = db_user_by_public_token(token)
    if not u:
        return render_template_string(
            '<h2 style="font-family:sans-serif;text-align:center;margin-top:4rem;color:#64748b">'
            'لینک نامعتبر یا منقضی شده است</h2>'
        ), 404
    return render_template('public_charts.html', token=token, owner_name=(
        (u.get('first_name') or '') + ' ' + (u.get('last_name') or '')
    ).strip() or (u.get('username') or 'کاربر'))


def _owner_name(u: dict) -> str:
    return ((u.get('first_name') or '') + ' ' + (u.get('last_name') or '')).strip() \
        or (u.get('username') or 'کاربر')


def _public_rate_items(uid: int) -> list[dict]:
    """تاپیک‌های چارت‌دار عمومی کاربر با آخرین نرخ، نرخ قبلی و جهت تغییر."""
    cfg = load_user_config(uid)
    items = []
    for g in cfg.get('groups') or []:
        for t in g.get('topics') or []:
            if not t.get('chart_enabled') or not t.get('public_chart_enabled', t.get('chart_enabled')):
                continue
            last, prev = latest_two_rates(uid, g.get('id'), int(t.get('topic_id') or 0))
            change = compute_change(
                last.get('value') if last else None,
                prev.get('value') if prev else None,
            )
            items.append({
                'group_id': g.get('id'),
                'group_title': g.get('title', ''),
                'topic_id': int(t.get('topic_id') or 0),
                'name': t.get('name', ''),
                'chart_label': t.get('chart_label', '') or t.get('name', ''),
                'chart_days': int(t.get('chart_days') or 7),
                'chart_order': int(t.get('chart_order') or 0),
                'last_value': last.get('value') if last else None,
                'last_time': last.get('created_at') if last else None,
                'previous_value': prev.get('value') if prev else None,
                'change': change,
            })
    # اولویت بالاتر (عدد کوچک‌تر) اول؛ سپس بر اساس نام برای ثبات
    items.sort(key=lambda x: (x['chart_order'], x['chart_label']))
    return items


@app.route('/api/public/<token>/charts')
def api_public_charts_list(token: str):
    """لیست تاپیک‌هایی که چارت فعال دارند برای این کاربر — بدون لاگین."""
    u = db_user_by_public_token(token)
    if not u:
        return jsonify({'ok': False, 'msg': 'invalid token'}), 404
    return jsonify({
        'ok': True,
        'owner': _owner_name(u),
        'charts': _public_rate_items(int(u['tg_id'])),
    })


# ══════════════════════════════════════════════════════════
#  Rate board (Telegram Mini App + public page)
# ══════════════════════════════════════════════════════════
@app.route('/privacy')
def privacy_page():
    """سیاست حریم خصوصی افزونهٔ مرورگر و Mini App تابلو نرخ (برای فروشگاه‌های افزونه)."""
    return render_template('privacy.html')


@app.route('/board')
def board_miniapp_page():
    """نقطهٔ ورود Mini App — توکن از startapp (tgWebAppStartParam) در JS خوانده می‌شود."""
    return render_template('board.html', token='')


@app.route('/board/<token>')
def board_page(token: str):
    if not db_user_by_public_token(token):
        return render_template_string(
            '<h2 style="font-family:sans-serif;text-align:center;margin-top:4rem;color:#64748b">'
            'لینک نامعتبر یا منقضی شده است</h2>'
        ), 404
    return render_template('board.html', token=token)


@app.route('/api/public/<token>/board')
def api_public_board(token: str):
    u = db_user_by_public_token(token)
    if not u:
        return jsonify({'ok': False, 'msg': 'invalid token'}), 404
    items = _public_rate_items(int(u['tg_id']))
    titles = []
    for it in items:
        if it['group_title'] and it['group_title'] not in titles:
            titles.append(it['group_title'])
    resp = jsonify({
        'ok': True,
        'owner': _owner_name(u),
        'title': ' · '.join(titles) or 'تابلو نرخ',
        'items': items,
        'server_time': time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime()),
    })
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def board_settings_path(tg_id: int) -> str:
    return os.path.join(user_dir(tg_id), 'board.json')


def load_board_settings(tg_id: int) -> dict:
    """ربات Mini App تابلو (می‌تواند غیر از ربات پنل باشد) — پیش‌فرض: ربات پنل."""
    try:
        with open(board_settings_path(tg_id), 'r', encoding='utf-8') as f:
            s = json.load(f) or {}
    except Exception:
        s = {}
    m = load_master()
    bot = (s.get('bot_username') or '').strip().lstrip('@')
    return {
        'bot_username': bot or m.get('bot_username', '').lstrip('@'),
        'app_name': (s.get('app_name') or '').strip() or m.get('board_app_name') or 'board',
        # توکن فقط وقتی ربات سفارشی است؛ وگرنه توکن ربات پنل
        'bot_token': (s.get('bot_token') or '').strip() if bot else m.get('bot_token', ''),
        'custom': bool(bot),
        'public_base_url': (s.get('public_base_url') or '').rstrip('/') or 'https://tel.ronibot.com',
    }


def _remember_base_url(tg_id: int):
    """آدرس عمومی سایت (برای دکمه‌ی web_app ربات) از درخواست فعلی — پشت nginx با X-Forwarded-Proto."""
    try:
        host = request.headers.get('Host', '')
        if not host or host.startswith(('127.0.0.1', 'localhost')):
            return
        proto = request.headers.get('X-Forwarded-Proto') or request.scheme or 'https'
        base = f'{proto}://{host}'
        path = board_settings_path(tg_id)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                cur = json.load(f) or {}
        except Exception:
            cur = {}
        if cur.get('public_base_url') != base:
            cur['public_base_url'] = base
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _bot_api(method: str, payload: dict, token: str = '') -> dict:
    import urllib.request
    import urllib.error
    token = token or load_master().get('bot_token', '')
    if not token:
        return {'ok': False, 'description': 'bot_token تنظیم نشده'}
    req = urllib.request.Request(
        f'https://api.telegram.org/bot{token}/{method}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode('utf-8'))
        except Exception:
            return {'ok': False, 'description': f'HTTP {e.code}'}
    except Exception as e:
        return {'ok': False, 'description': str(e)}


@app.route('/api/board/info')
@login_required
def api_board_info():
    uid = cur_uid()
    _remember_base_url(uid)
    tok = db_get_or_create_public_token(uid)
    s = load_board_settings(uid)
    bot, app_name = s['bot_username'], s['app_name']
    return jsonify({
        'ok': True,
        'url': url_for('board_page', token=tok),
        'miniapp_url': f'https://t.me/{bot}/{app_name}?startapp={tok}' if bot else '',
        'bot_username': bot,
        'app_name': app_name,
        'custom': s['custom'],
        'has_token': bool(s['bot_token']),
        'token_hint': ('…' + s['bot_token'][-4:]) if (s['custom'] and s['bot_token']) else '',
    })


EXTENSION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'extension')


@app.route('/api/board/extension.zip')
@login_required
def api_board_extension():
    """افزونهٔ مرورگر تابلو نرخ — config.js و host_permissions با آدرس و توکن همین حساب پر می‌شود."""
    import io
    import zipfile
    uid = cur_uid()
    firefox = request.args.get('browser') == 'firefox'
    _remember_base_url(uid)
    tok = db_get_or_create_public_token(uid)
    s = load_board_settings(uid)
    base = (s.get('public_base_url') or 'https://tel.ronibot.com').rstrip('/')
    bot, app_name = s['bot_username'], s['app_name']
    miniapp = f'https://t.me/{bot}/{app_name}' if bot else ''
    config_js = (
        '// ساخته‌شده توسط پنل TeleFilter\n'
        'self.TF_CONFIG = ' + json.dumps({'base': base, 'token': tok, 'miniapp': miniapp}, ensure_ascii=False) + ';\n'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(EXTENSION_DIR):
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, EXTENSION_DIR).replace(os.sep, '/')
                if rel == 'config.js':
                    z.writestr(rel, config_js)
                elif rel == 'manifest.json':
                    with open(full, 'r', encoding='utf-8') as f:
                        man = json.load(f)
                    man['host_permissions'] = [base + '/*']
                    if firefox:
                        # Firefox (MV3) هنوز service worker ندارد → background scripts + شناسهٔ gecko
                        man['background'] = {'scripts': ['config.js', 'common.js', 'background.js']}
                        man['browser_specific_settings'] = {'gecko': {
                            'id': 'rate-board@ronibot.com',
                            'strict_min_version': '142.0',   # data_collection_permissions: دسکتاپ ۱۴۰+، اندروید ۱۴۲+
                            'data_collection_permissions': {'required': ['none']},
                        }}
                    z.writestr(rel, json.dumps(man, ensure_ascii=False, indent=2))
                elif rel == 'README.md':
                    continue
                else:
                    z.write(full, rel)
    buf.seek(0)
    return send_file(buf, mimetype='application/zip', as_attachment=True,
                     download_name='telefilter-board-firefox.zip' if firefox else 'telefilter-board-extension.zip')


@app.route('/api/board/settings', methods=['POST'])
@login_required
def api_board_settings():
    """ذخیرهٔ ربات Mini App تابلو. bot_token خالی = توکن قبلی حفظ شود."""
    uid = cur_uid()
    data = request.get_json(silent=True) or {}
    try:
        with open(board_settings_path(uid), 'r', encoding='utf-8') as f:
            cur = json.load(f) or {}
    except Exception:
        cur = {}
    bot = str(data.get('bot_username') or '').strip().lstrip('@')
    app_name = str(data.get('app_name') or '').strip()
    token = str(data.get('bot_token') or '').strip()
    import re
    if bot and not re.fullmatch(r'[A-Za-z0-9_]{5,32}', bot):
        return jsonify({'ok': False, 'msg': 'نام کاربری ربات نامعتبر است'}), 400
    if app_name and not re.fullmatch(r'[A-Za-z0-9_]{3,64}', app_name):
        return jsonify({'ok': False, 'msg': 'short name مینی‌اپ نامعتبر است'}), 400
    if token and not re.fullmatch(r'\d+:[A-Za-z0-9_-]{30,}', token):
        return jsonify({'ok': False, 'msg': 'توکن ربات نامعتبر است'}), 400
    if token:
        me = _bot_api('getMe', {}, token=token)
        if not me.get('ok'):
            return jsonify({'ok': False, 'msg': f'توکن کار نکرد: {me.get("description", "")}'}), 400
        real = me['result'].get('username', '')
        if bot and real.lower() != bot.lower():
            return jsonify({'ok': False, 'msg': f'این توکن مال @{real} است، نه @{bot}'}), 400
        bot = bot or real
    if bot and cur.get('bot_username', '').lower() != bot.lower() and not token:
        cur.pop('bot_token', None)   # ربات عوض شد → توکن قبلی معتبر نیست
    cur['bot_username'] = bot
    cur['app_name'] = app_name
    if token:
        cur['bot_token'] = token
    if not bot:
        cur.pop('bot_token', None)
    with open(board_settings_path(uid), 'w', encoding='utf-8') as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════
#  AI rate assistant (bot in group: mention / reply / /ask, inline)
# ══════════════════════════════════════════════════════════
def assistant_settings_path(tg_id: int) -> str:
    return os.path.join(user_dir(tg_id), 'assistant.json')


def load_assistant_settings(tg_id: int) -> dict:
    try:
        with open(assistant_settings_path(tg_id), 'r', encoding='utf-8') as f:
            s = json.load(f) or {}
    except Exception:
        s = {}
    def _int(v, d, lo, hi):
        try:
            return max(lo, min(int(v), hi))
        except (TypeError, ValueError):
            return d
    w = s.get('weekly') or {}
    wtime = str(w.get('time') or '10:00')
    import re
    if not re.fullmatch(r'([01]?\d|2[0-3]):[0-5]\d', wtime):
        wtime = '10:00'
    return {
        'enabled': bool(s.get('enabled', False)),
        'groups': [str(g) for g in (s.get('groups') or [])],
        'gemini_key': str(s.get('gemini_key') or ''),
        'model': str(s.get('model') or ''),
        'daily_limit': _int(s.get('daily_limit', 20), 20, 0, 1000),
        'alert_limit': _int(s.get('alert_limit', 5), 5, 1, 50),
        'weekly': {'enabled': bool(w.get('enabled', False)),
                   'weekday': _int(w.get('weekday', 4), 4, 0, 6), 'time': wtime},
    }


def _assistant_registry() -> list[dict]:
    """برای bot_assistant: کاربرانی که دستیار را روشن کرده‌اند."""
    out = []
    try:
        uids = [int(d) for d in os.listdir(USERS_DIR) if d.isdigit()]
    except Exception:
        uids = []
    for uid in uids:
        if not os.path.exists(assistant_settings_path(uid)):
            continue
        s = load_assistant_settings(uid)
        if not s['enabled']:
            continue
        b = load_board_settings(uid)
        out.append({
            'uid': uid, 'bot_token': b['bot_token'], 'bot_username': b['bot_username'],
            'settings': s, 'groups': load_user_config(uid).get('groups') or [],
            'base_url': b['public_base_url'],
        })
    return out


# فقط پروسه‌ی leader (همانی که قفل forwarder را گرفته) getUpdates می‌کند
if fcntl is None or _fwd_lock_handle is not None:
    try:
        import bot_assistant
        # رندر Playwright باید روی همان event loop تلگرام اجرا شود (browser به آن وابسته است)
        bot_assistant.start(_assistant_registry, run_coro=lambda coro, timeout=40: tg_run(coro, timeout=timeout))
    except Exception as _e:
        print(f'[TeleFilter] assistant disabled: {_e}')
        bot_assistant = None
else:
    bot_assistant = None


@app.route('/api/assistant/settings', methods=['GET'])
@login_required
def api_assistant_get():
    uid = cur_uid()
    _remember_base_url(uid)
    s = load_assistant_settings(uid)
    b = load_board_settings(uid)
    status = bot_assistant.status_for(b['bot_token']) if (bot_assistant and b['bot_token']) else {'state': 'stopped'}
    try:
        import assistant_store
        alerts = assistant_store.owner_alerts(uid, 30)
    except Exception:
        alerts = []
    return jsonify({
        'ok': True,
        'enabled': s['enabled'], 'groups': s['groups'], 'model': s['model'],
        'daily_limit': s['daily_limit'], 'alert_limit': s['alert_limit'], 'weekly': s['weekly'],
        'alerts': [{k: a[k] for k in ('id', 'topic_label', 'tg_user_name', 'op', 'target', 'created_at',
                                      'fired_at', 'fired_value', 'active')} for a in alerts],
        'has_key': bool(s['gemini_key']), 'key_hint': ('…' + s['gemini_key'][-4:]) if s['gemini_key'] else '',
        'bot_username': b['bot_username'], 'has_bot_token': bool(b['bot_token']),
        'status': status,
        'logs': bot_assistant.get_logs(uid) if bot_assistant else [],
    })


@app.route('/api/assistant/settings', methods=['POST'])
@login_required
def api_assistant_save():
    uid = cur_uid()
    data = request.get_json(silent=True) or {}
    cur = load_assistant_settings(uid)
    key = str(data.get('gemini_key') or '').strip()
    model = str(data.get('model') or '').strip()
    import re
    if model and not re.fullmatch(r'[A-Za-z0-9._-]{3,64}', model):
        return jsonify({'ok': False, 'msg': 'نام مدل نامعتبر است'}), 400
    if key:
        try:
            import llm_client
            llm_client.ping(key, model or llm_client.DEFAULT_MODEL)
        except Exception as e:
            return jsonify({'ok': False, 'msg': f'کلید یا مدل کار نکرد: {e}'}), 400
        cur['gemini_key'] = key
    valid_groups = {g.get('id') for g in load_user_config(uid).get('groups') or []}
    cur.update({
        'enabled': bool(data.get('enabled')),
        'groups': [g for g in (data.get('groups') or []) if g in valid_groups],
        'model': model,
        'daily_limit': data.get('daily_limit', cur['daily_limit']),
        'alert_limit': data.get('alert_limit', cur['alert_limit']),
        'weekly': data.get('weekly') or cur['weekly'],
    })
    with open(assistant_settings_path(uid), 'w', encoding='utf-8') as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    # نرمال‌سازی (محدوده‌ها، فرمت ساعت) با همان loader و ذخیره‌ی نتیجه
    norm = load_assistant_settings(uid)
    with open(assistant_settings_path(uid), 'w', encoding='utf-8') as f:
        json.dump(norm, f, ensure_ascii=False, indent=2)
    if bot_assistant:
        bot_assistant.refresh()
    return jsonify({'ok': True})


@app.route('/api/assistant/weekly_test', methods=['POST'])
@login_required
def api_assistant_weekly_test():
    """ارسال فوری گزارش هفتگی در تالار گروه (آزمایشی)."""
    uid = cur_uid()
    data = request.get_json(silent=True) or {}
    g = find_group(load_user_config(uid), str(data.get('group_id') or ''))
    if not g or not g.get('telegram_id'):
        return jsonify({'ok': False, 'msg': 'گروه متصل پیدا نشد'}), 400
    b = load_board_settings(uid)
    if not b['bot_token']:
        return jsonify({'ok': False, 'msg': 'توکن ربات تنظیم نشده'}), 400
    import bot_assistant as ba
    if ba._run_coro is None and bot_assistant is not None:
        ba._run_coro = lambda coro, timeout=40: tg_run(coro, timeout=timeout)
    entry = {'uid': uid, 'bot_token': b['bot_token'], 'bot_username': b['bot_username'],
             'settings': load_assistant_settings(uid), 'groups': load_user_config(uid).get('groups') or []}
    def _run():
        try:
            r = ba.send_weekly(entry, g)
            ba.log_event(uid, 'weekly', user='test', q=g.get('title', ''),
                         error='' if r.get('ok') else r.get('description', ''))
        except Exception as e:
            ba.log_event(uid, 'weekly', user='test', q=g.get('title', ''), error=str(e))
    # Gemini + رندر چارت چند ثانیه طول می‌کشد؛ worker تک‌نخی gunicorn را بلاک نکن
    threading.Thread(target=_run, daemon=True).start()
    return jsonify({'ok': True, 'msg': 'گزارش در حال ساخت است و تا چند ثانیهٔ دیگر در تالار ارسال می‌شود'})


@app.route('/api/assistant/test', methods=['POST'])
@login_required
def api_assistant_test():
    """اجرای کامل pipeline روی یک سؤال، بدون تلگرام — برای امتحان از پنل."""
    uid = cur_uid()
    data = request.get_json(silent=True) or {}
    q = str(data.get('question') or '').strip()[:500]
    g = find_group(load_user_config(uid), str(data.get('group_id') or ''))
    if not q or not g:
        return jsonify({'ok': False, 'msg': 'سؤال و گروه لازم است'}), 400
    import bot_assistant as ba
    import base64
    if ba._run_coro is None:
        ba._run_coro = lambda coro, timeout=40: tg_run(coro, timeout=timeout)
    t0 = time.time()
    res = ba.answer_question(uid, g, load_assistant_settings(uid), q, with_chart=True)
    html_out = res['html']
    intent = (res.get('plan') or {}).get('intent')
    if intent in ('alert_set', 'alert_list'):
        html_out = ('🔔 درخواست هشدار تشخیص داده شد: ' + json.dumps(res.get('plan'), ensure_ascii=False)
                    + '\nهشدار به هویت تلگرام نیاز دارد؛ آن را در گروه با /ask بسازید.')
    png = res.get('png')
    return jsonify({'ok': True, 'html': html_out, 'plan': res.get('plan'),
                    'used_llm': res.get('used_llm'), 'error': res.get('error', ''),
                    'chart': ('data:image/png;base64,' + base64.b64encode(png).decode()) if png else '',
                    'ms': int((time.time() - t0) * 1000)})


# ── Mini App: پرسش از داخل تابلو (فقط داخل تلگرام، با تأیید initData) ──
_miniapp_charts: dict[str, tuple[float, bytes]] = {}


def verify_webapp_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> dict | None:
    """الگوریتم رسمی Telegram WebApp: secret = HMAC_SHA256(key='WebAppData', msg=bot_token)."""
    from urllib.parse import parse_qsl
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop('hash', '')
    if not received:
        return None
    check = '\n'.join(f'{k}={v}' for k, v in sorted(pairs.items()))
    secret = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    try:
        if time.time() - int(pairs.get('auth_date', '0')) > max_age:
            return None
        user = json.loads(pairs.get('user') or '{}')
    except (ValueError, TypeError):
        return None
    return user if user.get('id') else None


@app.route('/api/board/resolve', methods=['POST'])
def api_board_resolve():
    """Mini App بدون توکن در لینک (باز شدن از پروفایل ربات/چت خصوصی/لینک مستقیم):
    initData با توکن ربات امضا شده → ربات و صاحبش به‌طور قطعی مشخص می‌شود."""
    init_data = str((request.get_json(silent=True) or {}).get('initData') or '')
    if not init_data:
        return jsonify({'ok': False, 'msg': 'initData لازم است'}), 400
    try:
        uids = [int(d) for d in os.listdir(USERS_DIR) if d.isdigit()]
    except Exception:
        uids = []
    # کاربرانی که ربات Mini App/دستیار را تنظیم کرده‌اند؛ اولویت با دستیار-فعال‌ها
    cands = [u for u in uids if os.path.exists(board_settings_path(u)) or os.path.exists(assistant_settings_path(u))]
    cands.sort(key=lambda u: not load_assistant_settings(u)['enabled'])
    for uid in cands:
        bt = load_board_settings(uid)['bot_token']
        if bt and verify_webapp_init_data(init_data, bt):
            return jsonify({'ok': True, 'token': db_get_or_create_public_token(uid)})
    return jsonify({'ok': False, 'msg': 'تابلوی این ربات پیدا نشد'}), 404


@app.route('/api/public/<token>/ask', methods=['POST'])
def api_public_ask(token: str):
    u = db_user_by_public_token(token)
    if not u:
        return jsonify({'ok': False, 'msg': 'invalid token'}), 404
    uid = int(u['tg_id'])
    data = request.get_json(silent=True) or {}
    b = load_board_settings(uid)
    tg_user = verify_webapp_init_data(str(data.get('initData') or ''), b['bot_token'])
    if not tg_user:
        return jsonify({'ok': False, 'msg': 'پرسیدن فقط از داخل تلگرام ممکن است.'}), 403
    s = load_assistant_settings(uid)
    if not s['enabled'] or not s['groups']:
        return jsonify({'ok': False, 'msg': 'دستیار هوشمند فعال نیست.'}), 400
    q = str(data.get('question') or '').strip()[:500]
    if not q:
        return jsonify({'ok': False, 'msg': 'سؤال خالی است'}), 400
    import bot_assistant as ba
    groups = load_user_config(uid).get('groups') or []
    g = ba.pick_rate_group(groups, s['groups'])
    if not g:
        return jsonify({'ok': False, 'msg': 'هیچ‌کدام از گروه‌های دستیار نرخی ندارند'}), 400
    ok, why = ba.consume_quota(uid, int(tg_user['id']), s)
    if not ok:
        return jsonify({'ok': False, 'msg': 'کمی صبر کنید و دوباره بپرسید.' if why == 'cooldown' else why}), 429
    if ba._run_coro is None:
        ba._run_coro = lambda coro, timeout=40: tg_run(coro, timeout=timeout)
    res = ba.answer_question(uid, g, s, q, with_chart=True)
    intent = (res.get('plan') or {}).get('intent')
    html_out = res['html']
    if intent in ('alert_set', 'alert_list'):
        html_out = '🔔 برای ساخت یا دیدن هشدار، در گروه بنویسید: <code>/ask ' + \
                   __import__('html').escape(q) + '</code>'
    chart_url = ''
    if res.get('png'):
        now = time.time()
        for k in [k for k, (ts, _) in _miniapp_charts.items() if now - ts > 600]:
            _miniapp_charts.pop(k, None)
        cid = secrets.token_urlsafe(12)
        _miniapp_charts[cid] = (now, res['png'])
        chart_url = url_for('api_public_ask_chart', token=token, cid=cid)
    ba.log_event(uid, 'miniapp', user=tg_user.get('username') or tg_user.get('first_name') or '',
                 q=q[:200], intent=intent, llm=res.get('used_llm'), error=res.get('error', ''))
    return jsonify({'ok': True, 'html': html_out, 'chart': chart_url})


@app.route('/api/public/<token>/ask_chart/<cid>')
def api_public_ask_chart(token: str, cid: str):
    item = _miniapp_charts.get(cid)
    if not item or not db_user_by_public_token(token):
        return 'not found', 404
    from flask import Response
    return Response(item[1], mimetype='image/png', headers={'Cache-Control': 'private, max-age=600'})


@app.route('/api/groups/<group_id>/board_button', methods=['POST'])
@login_required
def api_board_button(group_id: str):
    """پیام دکمه‌دار تابلو نرخ را با ربات پنل در General گروه می‌فرستد و سنجاق می‌کند."""
    uid = cur_uid()
    cfg = load_user_config(uid)
    g = find_group(cfg, group_id)
    if not g or not g.get('telegram_id'):
        return jsonify({'ok': False, 'msg': 'گروه پیدا نشد یا به تلگرام متصل نیست'}), 404
    s = load_board_settings(uid)
    bot, app_name, bot_token = s['bot_username'], s['app_name'], s['bot_token']
    if not bot:
        return jsonify({'ok': False, 'msg': 'ربات Mini App تنظیم نشده'}), 400
    if not bot_token:
        return jsonify({'ok': False, 'msg': f'برای ارسال پیام، توکن ربات @{bot} را در تنظیمات تابلو وارد کنید'}), 400
    tok = db_get_or_create_public_token(uid)
    chat_id = int(g['telegram_id'])
    sent = _bot_api('sendMessage', {
        'chat_id': chat_id,
        'text': '📊 <b>تابلو نرخ لحظه‌ای</b>\nبرای دیدن آخرین نرخ‌ها دکمهٔ زیر را بزنید.',
        'parse_mode': 'HTML',
        'reply_markup': {'inline_keyboard': [[{
            'text': '📊 تابلو نرخ',
            'url': f'https://t.me/{bot}/{app_name}?startapp={tok}',
        }]]},
    }, token=bot_token)
    if not sent.get('ok'):
        desc = sent.get('description', '')
        hint = ''
        if 'not a member' in desc or 'chat not found' in desc or 'kicked' in desc:
            hint = f' — ربات @{bot} را به گروه اضافه کنید.'
        elif 'not enough rights' in desc or 'CHAT_WRITE_FORBIDDEN' in desc:
            hint = f' — ربات @{bot} اجازهٔ ارسال پیام ندارد.'
        return jsonify({'ok': False, 'msg': f'ارسال ناموفق: {desc}{hint}'}), 400
    msg_id = sent['result']['message_id']
    pin = _bot_api('pinChatMessage', {
        'chat_id': chat_id, 'message_id': msg_id, 'disable_notification': True,
    }, token=bot_token)
    return jsonify({
        'ok': True,
        'pinned': bool(pin.get('ok')),
        'msg': 'پیام ارسال و سنجاق شد ✓' if pin.get('ok') else
               f'پیام ارسال شد، ولی سنجاق نشد (ربات را ادمین با دسترسی Pin کنید): {pin.get("description", "")}',
    })


@app.route('/api/public/<token>/charts/<group_id>/<int:topic_id>/data')
def api_public_chart_data(token: str, group_id: str, topic_id: int):
    u = db_user_by_public_token(token)
    if not u:
        return jsonify({'ok': False, 'msg': 'invalid token'}), 404
    uid = int(u['tg_id'])
    cfg = load_user_config(uid)
    g = find_group(cfg, group_id) or {}
    topic = None
    for t in g.get('topics') or []:
        if int(t.get('topic_id') or 0) == int(topic_id):
            topic = t
            break
    if (
        not topic
        or not topic.get('chart_enabled')
        or not topic.get('public_chart_enabled', topic.get('chart_enabled'))
    ):
        return jsonify({'ok': False, 'msg': 'chart not public'}), 404
    hours = int(request.args.get('hours', 168))
    hours = max(1, min(hours, 24 * 180))
    result = get_rates_smart(uid, group_id, topic_id, since_hours=hours)
    last = latest_rate(uid, group_id, topic_id)
    return jsonify({
        'ok': True,
        'topic_id': topic_id,
        'group_id': group_id,
        'topic_name': topic.get('name', ''),
        'chart_label': topic.get('chart_label', '') or topic.get('name', ''),
        'group_title': g.get('title', ''),
        'rates': result['rates'],
        'mode': result['mode'],
        'latest': last,
        'count': result['count'],
        'hours': hours,
    })


@app.route('/api/forwarder/diag')
@login_required
def fwd_diag():
    """تشخیص لحظه‌ای: routes، اتصال، وضعیت — برای دیباگ کاربر."""
    uid = cur_uid()
    c = _tg_clients.get(uid)
    connected = False
    if c is not None:
        try:
            connected = bool(c.is_connected())
        except Exception:
            connected = False
    data = fwd._routes.get(uid) or {'source_map': {}, 'targets': {}, 'forum': {}}
    sources = []
    for peer_id, entries in data['source_map'].items():
        for r in entries:
            sources.append({
                'peer_id': peer_id,
                'group_id': r.get('gid'),
                'topic_id': r.get('topic_id') if r.get('is_forum') else None,
                'filters': r.get('filters') or [],
                'chart_enabled': bool(r.get('chart_enabled')),
                'forward_enabled': bool(r.get('forward_enabled', True)),
                'chart_message_enabled': bool(r.get('chart_message_enabled', True)),
                'forum_rate_enabled': bool(r.get('forum_rate_enabled', False)),
                'value_regex': r.get('value_regex') or '',
                'chart_label': r.get('chart_label') or '',
                'interval_minutes': int(r.get('interval_minutes') or 0),
            })
    for r in data.get('api_routes') or []:
        sources.append({
            'peer_id': None,
            'api': r.get('source_chat'),
            'group_id': r.get('gid'),
            'topic_id': r.get('topic_id') if r.get('is_forum') else None,
            'endpoint': (r.get('api_source') or {}).get('endpoint', ''),
            'chart_enabled': bool(r.get('chart_enabled')),
            'forward_enabled': bool(r.get('forward_enabled', True)),
            'interval_minutes': int(r.get('interval_minutes') or 0),
        })
    targets = [
        {'group_id': gid, 'title': getattr(ent, 'title', '') or getattr(ent, 'first_name', '') or str(gid)}
        for gid, ent in data['targets'].items()
    ]
    return jsonify({
        'uid': uid,
        'session_on_disk': session_on_disk(uid),
        'client_connected': connected,
        'forwarder_active': bool(_fwd_active.get(uid)),
        'status': fwd_status(uid),
        'stats': fwd.stats(uid),
        'sources': sources,
        'targets': targets,
    })


@app.route('/api/charts/status')
@login_required
def api_chart_status():
    """وضعیت matplotlib + لیست تاپیک‌هایی که چارت فعال دارند.
    با ?retry=1 یک تلاش مجدد برای لود matplotlib (پس از pip install) می‌کند.
    """
    try:
        import charts as _charts
        if request.args.get('retry') == '1':
            _charts.reload()
        ok = _charts.is_available()
        err = _charts.load_error() if not ok else ''
    except Exception as e:
        ok, err = False, f'charts module load failed: {type(e).__name__}: {e}'

    uid = cur_uid()
    cfg = load_user_config(uid)
    enabled_topics = []
    for g in cfg.get('groups') or []:
        for t in g.get('topics') or []:
            if not t.get('chart_enabled'):
                continue
            srcs = []
            for s in t.get('sources') or []:
                srcs.append({
                    'chat': s.get('chat', ''),
                    'value_regex': s.get('value_regex', '') or '',
                })
            enabled_topics.append({
                'group_id': g.get('id'),
                'group_title': g.get('title', ''),
                'topic_id': t.get('topic_id'),
                'name': t.get('name', ''),
                'chart_label': t.get('chart_label', '') or '',
                'chart_message_enabled': bool(t.get('chart_message_enabled', True)),
                'public_chart_enabled': bool(t.get('public_chart_enabled', t.get('chart_enabled'))),
                'forum_rate_enabled': bool(t.get('forum_rate_enabled', False)),
                'sources': srcs,
            })
    return jsonify({
        'matplotlib_available': ok,
        'error': err,
        'install_hint': 'pip install matplotlib و sudo apt install -y libgl1 libglib2.0-0',
        'enabled_topics': enabled_topics,
    })


@app.route('/api/charts/<group_id>/<int:topic_id>/test_send', methods=['POST'])
@login_required
def api_chart_test_send(group_id: str, topic_id: int):
    """ارسال دستی چارت آزمایشی به گروه/تاپیک برای دیباگ.
    اول با ApexCharts (Playwright) سعی می‌کند، در صورت ناموفقی به matplotlib برمی‌گردد.
    """
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'ok': False, 'msg': 'اتصال تلگرام برقرار نیست'}), 503

    cfg = load_user_config(uid)
    g = find_group(cfg, group_id)
    if not g:
        return jsonify({'ok': False, 'msg': 'گروه یافت نشد'}), 404
    is_forum = bool(g.get('is_forum'))
    chart_label = ''
    chart_days = 7
    for t in g.get('topics') or []:
        if int(t.get('topic_id') or 0) == int(topic_id):
            chart_label = t.get('chart_label') or t.get('name') or ''
            chart_days = int(t.get('chart_days') or 7)
            break

    data = get_rates_smart(uid, group_id, topic_id, since_hours=24 * chart_days)
    rates = data['rates']
    mode = data['mode']

    render_engine = 'matplotlib'
    png: bytes | None = None

    # 1) سعی با apex
    try:
        from apex_chart import render_chart_png as _apex_render
        async def _do_apex():
            return await _apex_render(rates, title=chart_label or f"Topic {topic_id}",
                                      mode=mode, days=chart_days)
        png = tg_run(_do_apex(), timeout=20)
        if png:
            render_engine = 'apex'
    except Exception as e:
        _charts_log.warning("apex render failed in test_send: %s", e)
        png = None

    # 2) fallback به matplotlib
    if not png:
        try:
            import charts as _charts
            if not _charts.is_available():
                return jsonify({
                    'ok': False,
                    'msg': 'هیچ‌یک از Apex/matplotlib در دسترس نیستند',
                    'error': _charts.load_error(),
                    'hint': 'playwright install --with-deps chromium  یا  apt install libgl1 libglib2.0-0',
                }), 500
            png = _charts.render_rate_chart(
                rates,
                title=chart_label or f"Topic {topic_id} (test)",
                y_label=chart_label or '',
            )
        except Exception as e:
            return jsonify({'ok': False, 'stage': 'render', 'msg': str(e)}), 500

    if not png:
        return jsonify({'ok': False, 'stage': 'render', 'msg': 'render returned empty'}), 500

    async def _send():
        target = await c.get_entity(int(g['telegram_id']))
        from config_util import get_last_chart_msg as _glcm, save_last_chart_msg as _slcm
        old = _glcm(uid, group_id, topic_id)
        named = fwd._named_png(chart_label or f'topic_{topic_id}', png)
        caption = f'📊 {chart_label} (test · {render_engine})'
        kwargs = {'caption': caption, 'force_document': False}
        if is_forum and topic_id and topic_id > 0:
            kwargs['reply_to'] = int(topic_id)
        sent = await c.send_file(target, file=named, **kwargs)
        if not sent or not hasattr(sent, 'id'):
            return None
        new_id = int(sent.id)
        _slcm(uid, group_id, topic_id, new_id)
        if old and int(old) != new_id:
            try:
                await c.delete_messages(target, [int(old)])
            except Exception:
                pass
        return new_id

    try:
        msg_id = tg_run(_send(), timeout=45)
        return jsonify({
            'ok': True, 'message_id': msg_id,
            'rates_count': len(rates), 'mode': mode, 'engine': render_engine,
        })
    except Exception as e:
        fw = fwd._flood_wait_seconds(e)
        if fw:
            mins = max(1, fw // 60)
            return jsonify({
                'ok': False, 'stage': 'send',
                'msg': f'تلگرام محدودیت موقت گذاشته — حدود {mins} دقیقه صبر کنید و دوباره تلاش کنید',
                'flood_wait_seconds': fw,
            }), 429
        return jsonify({'ok': False, 'stage': 'send', 'msg': str(e)}), 500

# ══════════════════════════════════════════════════════════
#  Backfill — واکشی تاریخچه‌ی نرخ‌ها از یک سورس
# ══════════════════════════════════════════════════════════
# هر job در حافظه: {key: {status, progress, stats, error, future, cancel_flag}}
# key = (uid, gid, tid, source_chat)
_backfill_jobs: dict[tuple, dict] = {}


def _bf_key(uid: int, gid: str, tid: int, src: str) -> tuple:
    return (int(uid), str(gid), int(tid), str(src))


@app.route('/api/backfill/start', methods=['POST'])
@login_required
def api_backfill_start():
    """شروع backfill برای یک سورس مشخص از یک تاپیک.

    body: { gid, tid, source_chat, days?, max_messages? }
    """
    uid = cur_uid()
    data = request.get_json() or {}
    gid = (data.get('gid') or '').strip()
    try:
        tid = int(data.get('tid') if data.get('tid') is not None else 0)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': 'tid نامعتبر'}), 400
    src = (data.get('source_chat') or '').strip()
    days = int(data.get('days') or 90)
    max_msgs = int(data.get('max_messages') or 50000)
    if not gid or not src:
        return jsonify({'ok': False, 'msg': 'gid و source_chat الزامی است'}), 400

    c = ensure_client(uid)
    if not c:
        return jsonify({'ok': False, 'msg': 'اتصال تلگرام برقرار نیست'}), 503

    cfg = load_user_config(uid)
    g = find_group(cfg, gid)
    if not g:
        return jsonify({'ok': False, 'msg': 'گروه یافت نشد'}), 404
    src_obj = None
    topic_obj = None
    for t in (g.get('topics') or []):
        if int(t.get('topic_id') or 0) == tid:
            topic_obj = t
            for s in (t.get('sources') or []):
                if (s.get('chat') or '').strip() == src:
                    src_obj = s
                    break
            break
    if not src_obj or not topic_obj:
        return jsonify({'ok': False, 'msg': 'سورس در این تاپیک یافت نشد'}), 404
    # توجه: value_regex اختیاری است — اگر خالی باشد، parse_value از heuristic
    # داخلی (اولین عدد ≥ ۲ رقم) استفاده می‌کند.

    key = _bf_key(uid, gid, tid, src)
    existing = _backfill_jobs.get(key)
    if existing and existing.get('status') == 'running':
        return jsonify({'ok': False, 'msg': 'این job در حال اجراست'}), 409

    cancel_flag = {'stop': False}
    state = {
        'status': 'running',
        'started_at': time.time(),
        'progress': {},
        'stats': None,
        'error': None,
        'days': days,
        'max_messages': max_msgs,
        'source_chat': src,
        'gid': gid, 'tid': tid,
        'cancel_flag': cancel_flag,
    }
    _backfill_jobs[key] = state

    filters = src_obj.get('filters') or []
    value_regex = src_obj.get('value_regex') or ''
    clean = bool(src_obj.get('clean_text'))
    value_formula = (src_obj.get('value_formula') or '').strip()

    async def _runner():
        try:
            stats = await fwd.backfill_source(
                uid, c, src, gid, tid,
                value_regex=value_regex,
                filters=filters,
                clean_text=clean,
                value_formula=value_formula,
                since_days=days,
                max_messages=max_msgs,
                progress_cb=lambda p: state.update({'progress': p}),
                is_cancelled=lambda: cancel_flag.get('stop', False),
            )
            state['stats'] = stats
            state['status'] = 'cancelled' if stats.get('cancelled') else 'done'
            state['progress'] = stats
        except Exception as e:
            state['status'] = 'error'
            state['error'] = str(e)
            _charts_log.error("[%s] backfill failed: %s", uid, e, exc_info=True)
        finally:
            state['finished_at'] = time.time()

    fut = asyncio.run_coroutine_threadsafe(_runner(), _tg_loop)
    state['future'] = fut
    return jsonify({'ok': True, 'key': list(key)})


def _bf_public(state: dict) -> dict:
    """نسخه‌ی قابل serial دیکشنری state (بدون future / cancel_flag)."""
    return {
        'status': state.get('status'),
        'progress': state.get('progress') or {},
        'stats': state.get('stats'),
        'error': state.get('error'),
        'days': state.get('days'),
        'max_messages': state.get('max_messages'),
        'source_chat': state.get('source_chat'),
        'started_at': state.get('started_at'),
        'finished_at': state.get('finished_at'),
    }


@app.route('/api/backfill/status', methods=['GET'])
@login_required
def api_backfill_status():
    """وضعیت یک job مشخص یا همه‌ی job های کاربر.

    query: gid, tid, source_chat (همگی اختیاری — اگر باشد یکی برمی‌گرداند)
    """
    uid = cur_uid()
    gid = (request.args.get('gid') or '').strip()
    src = (request.args.get('source_chat') or '').strip()
    tid_raw = request.args.get('tid')
    if gid and src and tid_raw is not None:
        try:
            tid = int(tid_raw)
        except ValueError:
            return jsonify({'ok': False, 'msg': 'tid نامعتبر'}), 400
        key = _bf_key(uid, gid, tid, src)
        st = _backfill_jobs.get(key)
        if not st:
            return jsonify({'ok': True, 'state': None})
        return jsonify({'ok': True, 'state': _bf_public(st)})
    jobs = {}
    for k, st in _backfill_jobs.items():
        if k[0] != uid:
            continue
        jobs[f'{k[1]}|{k[2]}|{k[3]}'] = _bf_public(st)
    return jsonify({'ok': True, 'jobs': jobs})


@app.route('/api/charts/<group_id>/<int:topic_id>/reaggregate', methods=['POST'])
@login_required
def api_chart_reaggregate(group_id: str, topic_id: int):
    """محاسبه‌ی مجدد aggregation روزانه — برای مواردی که قبلاً backfill شده ولی aggregate نشده."""
    uid = cur_uid()
    days_back = int((request.get_json() or {}).get('days', 180))
    try:
        days = list_days_in_range(uid, group_id, topic_id, since_days=days_back)
        n = aggregate_rate_daily(uid, group_id, topic_id, days=days)
        return jsonify({'ok': True, 'aggregated_days': n})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 500


@app.route('/api/backfill/cancel', methods=['POST'])
@login_required
def api_backfill_cancel():
    uid = cur_uid()
    data = request.get_json() or {}
    gid = (data.get('gid') or '').strip()
    src = (data.get('source_chat') or '').strip()
    try:
        tid = int(data.get('tid') if data.get('tid') is not None else 0)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': 'tid نامعتبر'}), 400
    key = _bf_key(uid, gid, tid, src)
    st = _backfill_jobs.get(key)
    if not st:
        return jsonify({'ok': False, 'msg': 'job یافت نشد'}), 404
    if st.get('status') != 'running':
        return jsonify({'ok': False, 'msg': 'این job در حال اجرا نیست'}), 409
    flag = st.get('cancel_flag')
    if flag:
        flag['stop'] = True
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════
#  Routes — API: Auth (Telegram login from panel)
# ══════════════════════════════════════════════════════════
def _finish_telethon_login(uid: int):
    initialize_user_config(uid)
    reset_tg_client(uid)
    auto_start_fwd(uid)

def _qr_wait_thread(uid: int):
    st = _qr_state.get(uid)
    if not st:
        return
    try:
        tg_run(st['qr'].wait(), timeout=120)
        _tg_connected[uid] = True
        _tg_auth.setdefault(uid, {})['phase'] = 'done'
        st['done'] = True
        _finish_telethon_login(uid)
    except Exception as e:
        st['error'] = str(e)

@app.route('/api/auth/prepare', methods=['POST'])
@login_required
def auth_prepare():
    """
    آماده‌سازی اتصال Telethon پس از لاگین ویجت:
    - اگر session هست → already
    - اگر شماره ذخیره شده → ارسال خودکار کد (بدون تایپ شماره)
    - وگرنه → QR با همان اکانت تلگرام (بدون شماره)
    """
    uid = cur_uid()
    user = db_get_user(uid) or {}
    if session_on_disk(uid):
        try:
            if tg_run(_telegram_ready_async(uid), timeout=25):
                return jsonify({
                    'ok': True, 'already': True,
                    'first_name': user.get('first_name', ''),
                })
        except Exception:
            pass

    try:
        c = tg_run(_client_connect(uid), timeout=20)
    except Exception:
        c = None
    if not c:
        return jsonify({'error': 'API سرور تنظیم نشده'}), 503

    # پس از جابجایی سرور / FloodWait، ارسال خودکار SMS سهمیه کد را می‌سوزاند.
    # همیشه اول QR؛ مسیر شماره فقط با کلیک دستی «ارسال کد».
    async def _start_qr():
        if await c.is_user_authorized():
            return {'already': True}
        qr = await c.qr_login()
        return qr

    try:
        qr = tg_run(_start_qr(), timeout=30)
    except Exception as e:
        err = str(e)
        phone = (user.get('phone') or '').strip()
        return jsonify({
            'error': err,
            'hint': 'اگر کد SMS تمام شده، چند ساعت صبر کنید یا از QR در اپ تلگرام استفاده کنید',
            'fallback_phone': bool(phone),
            'masked_phone': _mask_phone(phone) if phone else '',
        }), 500

    if isinstance(qr, dict) and qr.get('already'):
        _tg_connected[uid] = True
        _finish_telethon_login(uid)
        return jsonify({'ok': True, 'already': True})

    _qr_state[uid] = {'qr': qr, 'done': False, 'error': None}
    threading.Thread(target=_qr_wait_thread, args=(uid,), daemon=True).start()
    phone = (user.get('phone') or '').strip()
    return jsonify({
        'ok': True,
        'step': 'qr',
        'qr_url': qr.url,
        'first_name': user.get('first_name', ''),
        'username': user.get('username', ''),
        'masked_phone': _mask_phone(phone) if phone else '',
    })

@app.route('/api/auth/qr_status')
@login_required
def auth_qr_status():
    uid = cur_uid()
    st = _qr_state.get(uid)
    if not st:
        return jsonify({'pending': True})
    if st.get('error'):
        err = st['error']
        _qr_state.pop(uid, None)
        return jsonify({'error': str(err)}), 400
    if st.get('done'):
        _qr_state.pop(uid, None)
        return jsonify({'ok': True, 'done': True})
    return jsonify({'pending': True})

@app.route('/api/auth/send_code', methods=['POST'])
@login_required
def auth_send_code():
    uid = cur_uid()
    try:
        c = tg_run(_client_connect(uid), timeout=15)
    except Exception:
        c = None
    if not c:
        return jsonify({'error': 'API سرور تنظیم نشده یا اتصال برقرار نشد'}), 503
    phone = (request.get_json() or {}).get('phone', '').strip()
    if not phone:
        return jsonify({'error': 'شماره تلفن وارد نشده'}), 400
    try:
        sent = tg_run(c.send_code_request(phone))
        _tg_auth[uid].update(phase='code_sent', phone=phone,
                             phone_code_hash=sent.phone_code_hash)
        db_save_phone(uid, phone)
        return jsonify({'ok': True})
    except Exception as e:
        msg = str(e)
        low = msg.lower()
        if 'all available options' in low or 'resendcode' in low or 'phone code' in low:
            msg = (
                'تلگرام فعلاً کد جدید برای این شماره نمی‌فرستد '
                '(سهمیه SMS/تماس تمام شده). ۱ تا چند ساعت صبر کنید، '
                'یا با QR در اپ تلگرام لاگین کنید — دکمه ارسال کد را مکرر نزنید.'
            )
        return jsonify({'error': msg}), 500

@app.route('/api/auth/verify_code', methods=['POST'])
@login_required
def auth_verify_code():
    uid  = cur_uid()
    c    = _tg_clients.get(uid)
    if not c:
        return jsonify({'error': 'ابتدا کد را درخواست کن'}), 400
    code = (request.get_json() or {}).get('code', '').strip()
    if not code: return jsonify({'error': 'کد وارد نشده'}), 400
    try:
        tg_run(c.sign_in(_tg_auth[uid]['phone'], code,
                         phone_code_hash=_tg_auth[uid]['phone_code_hash']))
        _tg_connected[uid] = True
        _tg_auth[uid]['phase'] = 'done'
        db_save_phone(uid, _tg_auth[uid].get('phone', ''))
        _finish_telethon_login(uid)
        return jsonify({'ok': True})
    except PhoneCodeInvalidError:
        return jsonify({'error': 'کد اشتباه است'}), 400
    except SessionPasswordNeededError:
        _tg_auth[uid]['phase'] = 'need_2fa'
        return jsonify({'ok': False, 'need_2fa': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/auth/verify_2fa', methods=['POST'])
@login_required
def auth_verify_2fa():
    uid = cur_uid()
    c   = _tg_clients.get(uid)
    if not c:
        return jsonify({'error': 'ابتدا کد را درخواست کن'}), 400
    pw  = (request.get_json() or {}).get('password', '')
    try:
        tg_run(c.sign_in(password=pw))
        _tg_connected[uid] = True
        _tg_auth[uid]['phase'] = 'done'
        _finish_telethon_login(uid)
        return jsonify({'ok': True})
    except PasswordHashInvalidError:
        return jsonify({'error': 'رمز اشتباه است'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ══════════════════════════════════════════════════════════
#  Routes — API: Telegram Topics
# ══════════════════════════════════════════════════════════
def _group_telegram_id(cfg: dict, group_id: str) -> int | None:
    g = find_group(cfg, group_id)
    if not g or not g.get('telegram_id'):
        return None
    try:
        return int(g['telegram_id'])
    except (TypeError, ValueError):
        return None


def _fetch_forum_topics(c, tg_gid: int):
    return tg_run(c(GetForumTopicsRequest(
        peer=tg_gid, offset_date=None, offset_id=0, offset_topic=0, limit=100, q=None
    )))


def _peer_is_forum(c, tg_gid: int, cfg: dict, group_id: str) -> bool:
    g = find_group(cfg, group_id) if group_id else None
    if g and 'is_forum' in g:
        return bool(g['is_forum'])
    try:
        ent = tg_run(c.get_entity(tg_gid))
        return bool(getattr(ent, 'forum', False))
    except Exception:
        return False


def _resolve_member(c, ref: str):
    ref = (ref or '').strip()
    if not ref:
        raise ValueError('شناسه عضو خالی است')
    if ref.startswith('@'):
        ref = ref[1:]
    try:
        uid = int(ref)
        return tg_run(c.get_entity(uid))
    except (TypeError, ValueError):
        return tg_run(c.get_entity(ref))


def _topic_id_from_create_result(result, c, tg_gid: int, title: str) -> int | None:
    for upd in getattr(result, 'updates', []) or []:
        msg = getattr(upd, 'message', None)
        if not msg:
            continue
        act = getattr(msg, 'action', None)
        if isinstance(act, MessageActionTopicCreate):
            return msg.id
    for attempt in range(5):
        if attempt:
            time.sleep(0.4)
        try:
            res = _fetch_forum_topics(c, tg_gid)
            matches = [t for t in res.topics if getattr(t, 'title', None) == title]
            if matches:
                return matches[-1].id
        except Exception:
            pass
    return None


@app.route('/api/dashboard/stats')
@login_required
def api_dashboard_stats():
    uid = cur_uid()
    cfg = load_user_config(uid)
    group_id = request.args.get('group_id', '').strip() or None
    if group_id:
        g = find_group(cfg, group_id)
        if not g:
            return jsonify({'error': 'not_found'}), 404
        stats = group_config_stats(cfg, group_id)
        stats.update(dashboard_stats(uid, group_id))
    else:
        stats = config_stats(cfg)
        stats.update(dashboard_stats(uid))
    stats['bot'] = fwd_status(uid)
    stats['connected'] = session_on_disk(uid)
    return jsonify(stats)


@app.route('/api/groups/<group_id>/info')
@login_required
def group_telegram_info(group_id: str):
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected', 'msg': 'ابتدا با شماره تلفن وارد تلگرام شو'}), 503
    cfg = load_user_config(uid)
    tg_gid = _group_telegram_id(cfg, group_id)
    if tg_gid is None:
        return jsonify({'error': 'no_group'}), 400
    g = find_group(cfg, group_id)

    async def _fetch():
        entity = await c.get_entity(tg_gid)
        about = ''
        members_count = getattr(entity, 'participants_count', None)
        if HAS_FULL_CHANNEL and hasattr(entity, 'id'):
            try:
                inp = InputChannel(entity.id, entity.access_hash)
                full = await c(GetFullChannelRequest(channel=inp))
                about = getattr(full.full_chat, 'about', None) or ''
                members_count = getattr(full.full_chat, 'participants_count', members_count)
            except Exception:
                pass
        participants = []
        try:
            async for p in c.iter_participants(entity, limit=40):
                name = ' '.join(filter(None, [
                    getattr(p, 'first_name', '') or '',
                    getattr(p, 'last_name', '') or '',
                ])).strip() or getattr(p, 'username', '') or str(p.id)
                participants.append({
                    'id': p.id,
                    'name': name,
                    'username': getattr(p, 'username', '') or '',
                    'is_bot': bool(getattr(p, 'bot', False)),
                })
        except Exception:
            pass
        return {
            'title': getattr(entity, 'title', None) or (g.get('title') if g else ''),
            'about': about,
            'members_count': members_count,
            'telegram_id': str(tg_gid),
            'is_forum': bool(getattr(entity, 'forum', False)),
            'username': getattr(entity, 'username', '') or '',
            'participants': participants,
        }

    try:
        info = tg_run(_fetch(), timeout=45)
        return jsonify({'ok': True, **info})
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500


@app.route('/api/telegram/dialogs')
@login_required
def list_tg_dialogs():
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected', 'msg': 'ابتدا با شماره تلفن وارد تلگرام شو'}), 503
    cfg = load_user_config(uid)
    linked = {str(g.get('telegram_id')) for g in cfg.get('groups') or []}

    async def _fetch():
        items = []
        async for d in c.iter_dialogs(limit=300):
            ent = d.entity
            tid = str(d.id)
            if isinstance(ent, Channel):
                if not (
                    getattr(ent, 'megagroup', False)
                    or getattr(ent, 'gigagroup', False)
                    or getattr(ent, 'broadcast', False)
                ):
                    continue
                kind = 'channel' if getattr(ent, 'broadcast', False) else 'supergroup'
                items.append({
                    'id': d.id,
                    'title': d.name or tid,
                    'is_forum': bool(getattr(ent, 'forum', False)),
                    'kind': kind,
                    'already_linked': tid in linked,
                })
            elif isinstance(ent, Chat):
                items.append({
                    'id': d.id,
                    'title': d.name or tid,
                    'is_forum': False,
                    'kind': 'group',
                    'already_linked': tid in linked,
                })
        return items

    try:
        dialogs = tg_run(_fetch(), timeout=60)
        return jsonify({'dialogs': dialogs})
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500


@app.route('/api/groups/link', methods=['POST'])
@login_required
def link_group():
    uid = cur_uid()
    data = request.get_json() or {}
    try:
        telegram_id = int(data.get('telegram_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid_id'}), 400
    title = (data.get('title') or '').strip() or str(telegram_id)
    is_forum = bool(data.get('is_forum', False))
    cfg = load_user_config(uid)
    for g in cfg.get('groups') or []:
        if str(g.get('telegram_id')) == str(telegram_id):
            return jsonify({'ok': True, 'group': g, 'exists': True})
    g = {
        'id': new_group_id(),
        'title': title,
        'telegram_id': str(telegram_id),
        'origin': 'linked',
        'is_forum': is_forum,
        'topics': [],
    }
    cfg.setdefault('groups', []).append(g)
    save_user_config(uid, cfg)
    auto_start_fwd(uid)
    return jsonify({'ok': True, 'group': g})


@app.route('/api/groups/create', methods=['POST'])
@login_required
def create_group():
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected'}), 503
    if not HAS_CREATE_CHANNEL:
        return jsonify({'error': 'no_api', 'msg': 'telethon upgrade required'}), 501
    data = request.get_json() or {}
    title = data.get('title', '').strip()
    use_forum = bool(data.get('forum', True))
    if not title:
        return jsonify({'error': 'no_title'}), 400

    async def _create():
        return await c(CreateChannelRequest(
            title=title,
            about='TeleFilter',
            megagroup=True,
            forum=use_forum,
        ))

    try:
        result = tg_run(_create())
        ch = result.chats[0]
        telegram_id = get_peer_id(ch)
        cfg = load_user_config(uid)
        g = {
            'id': new_group_id(),
            'title': title,
            'telegram_id': str(telegram_id),
            'origin': 'created',
            'is_forum': use_forum,
            'topics': [],
        }
        cfg.setdefault('groups', []).append(g)
        save_user_config(uid, cfg)
        auto_start_fwd(uid)
        return jsonify({'ok': True, 'group': g})
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500


@app.route('/api/groups/<group_id>', methods=['DELETE'])
@login_required
def delete_group(group_id: str):
    uid = cur_uid()
    cfg = load_user_config(uid)
    before = len(cfg.get('groups') or [])
    cfg['groups'] = [g for g in cfg.get('groups') or [] if g.get('id') != group_id]
    if len(cfg['groups']) == before:
        return jsonify({'error': 'not_found'}), 404
    save_user_config(uid, cfg)
    auto_start_fwd(uid)
    return jsonify({'ok': True})


@app.route('/api/groups/<group_id>/members', methods=['POST'])
@login_required
def group_add_member(group_id: str):
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected'}), 503
    if not HAS_INVITE_API:
        return jsonify({'error': 'no_api'}), 501
    cfg = load_user_config(uid)
    tg_gid = _group_telegram_id(cfg, group_id)
    if tg_gid is None:
        return jsonify({'error': 'no_group'}), 404
    ref = (request.get_json() or {}).get('user', '').strip()
    try:
        user_ent = _resolve_member(c, ref)
        channel = tg_run(c.get_entity(tg_gid))

        async def _invite():
            await c(InviteToChannelRequest(channel=channel, users=[user_ent]))

        tg_run(_invite())
        return jsonify({'ok': True, 'msg': 'دعوت ارسال شد'})
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500


@app.route('/api/groups/<group_id>/members/<int:member_id>', methods=['DELETE'])
@login_required
def group_remove_member(group_id: str, member_id: int):
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected'}), 503
    cfg = load_user_config(uid)
    tg_gid = _group_telegram_id(cfg, group_id)
    if tg_gid is None:
        return jsonify({'error': 'no_group'}), 404
    try:
        channel = tg_run(c.get_entity(tg_gid))

        async def _kick():
            await c.kick_participant(channel, member_id)

        tg_run(_kick())
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500


@app.route('/api/telegram/topics', methods=['GET'])
@login_required
def get_tg_topics():
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected', 'msg': 'ابتدا با شماره تلفن وارد تلگرام شو'}), 503
    if not HAS_FORUM_API:
        return jsonify({'error': 'no_api', 'msg': 'pip install --upgrade telethon'}), 501
    group_id = request.args.get('group_id', '').strip()
    cfg = load_user_config(uid)
    tg_gid = _group_telegram_id(cfg, group_id) if group_id else None
    if tg_gid is None and cfg.get('groups'):
        tg_gid = _group_telegram_id(cfg, cfg['groups'][0]['id'])
    if tg_gid is None:
        return jsonify({'error': 'no_group', 'msg': 'ابتدا یک گروه اضافه کن'}), 400
    try:
        is_forum = _peer_is_forum(c, tg_gid, cfg, group_id)
        if not is_forum:
            return jsonify({
                'topics': [{'id': 0, 'title': 'چت اصلی'}],
                'is_forum': False,
            })
        result = _fetch_forum_topics(c, tg_gid)
        return jsonify({
            'topics': [{'id': t.id, 'title': t.title} for t in result.topics],
            'is_forum': True,
        })
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500

@app.route('/api/telegram/topics', methods=['POST'])
@login_required
def create_tg_topic():
    uid = cur_uid()
    c = ensure_client(uid)
    if not c:
        return jsonify({'error': 'not_connected', 'msg': 'ابتدا با شماره تلفن وارد تلگرام شو'}), 503
    if not HAS_FORUM_API:
        return jsonify({'error': 'no_api', 'msg': 'pip install --upgrade telethon'}), 501
    data  = request.get_json() or {}
    title = data.get('title', '').strip()
    group_id = data.get('group_id', '').strip()
    if not title:
        return jsonify({'error': 'no_title', 'msg': 'عنوان Topic الزامی است'}), 400
    cfg = load_user_config(uid)
    tg_gid = _group_telegram_id(cfg, group_id)
    if tg_gid is None:
        return jsonify({'error': 'no_group', 'msg': 'گروه انتخاب نشده'}), 400
    if not _peer_is_forum(c, tg_gid, cfg, group_id):
        return jsonify({'error': 'not_forum', 'msg': 'این گروه Forum نیست — از «چت اصلی» برای فوروارد استفاده کن'}), 400
    try:
        result = tg_run(c(CreateForumTopicRequest(
            peer=tg_gid, title=title, random_id=secrets.randbits(63),
        )))
        topic_id = _topic_id_from_create_result(result, c, tg_gid, title)
        return jsonify({'ok': True, 'topic_id': topic_id, 'title': title, 'group_id': group_id})
    except FloodWaitError as e:
        sec = int(getattr(e, 'seconds', 30) or 30)
        return jsonify({'error': 'flood', 'msg': f'تلگرام محدودیت گذاشته — حدود {sec} ثانیه صبر کن'}), 429
    except Exception as e:
        return jsonify({'error': 'api', 'msg': str(e)}), 500

# ══════════════════════════════════════════════════════════
#  Routes — Admin
# ══════════════════════════════════════════════════════════
@app.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_list_users():
    users = db_all_users()
    # وضعیت از کش حافظه — بدون connect/await تا لیست با تعداد کاربران کند نشود
    for u in users:
        uid = u['tg_id']
        u['bot_status'] = fwd_status(uid)
        c = _tg_clients.get(uid)
        try:
            alive = bool(c is not None and c.is_connected())
        except Exception:
            alive = False
        u['tg_connected'] = alive and bool(_tg_connected.get(uid))
    return jsonify({'users': users})

@app.route('/api/admin/users/<int:uid>/approve', methods=['POST'])
@admin_required
def admin_approve(uid: int):
    is_admin = (request.get_json() or {}).get('admin', False)
    db_set_approval(uid, approved=True, admin=is_admin)
    initialize_user_config(uid)
    ensure_client(uid)
    auto_start_fwd(uid)
    return jsonify({'ok': True})

@app.route('/api/admin/users/<int:uid>/revoke', methods=['POST'])
@admin_required
def admin_revoke(uid: int):
    # نمی‌توانی دسترسی خودت را لغو کنی
    if uid == cur_uid():
        return jsonify({'error': 'نمی‌توانی دسترسی خودت را لغو کنی'}), 400
    stop_fwd(uid)
    db_set_approval(uid, approved=False, admin=False)
    return jsonify({'ok': True})

@app.route('/api/admin/users/<int:uid>', methods=['DELETE'])
@admin_required
def admin_delete_user(uid: int):
    if uid == cur_uid():
        return jsonify({'error': 'نمی‌توانی خودت را حذف کنی'}), 400
    stop_fwd(uid)
    db_delete_user(uid)
    return jsonify({'ok': True})

@app.route('/api/admin/master', methods=['GET'])
@admin_required
def admin_get_master():
    m = load_master()
    # api_hash و bot_token را mask کن
    safe = {
        'api_id':       m.get('api_id', ''),
        'api_hash':     ('*' * 28 + m.get('api_hash','')[-4:]) if m.get('api_hash') else '',
        'bot_token':    ('*' * 40 + m.get('bot_token','')[-6:]) if m.get('bot_token') else '',
        'bot_username': m.get('bot_username', ''),
    }
    return jsonify(safe)

# ══════════════════════════════════════════════════════════
if __name__ == '__main__':
    if not master_ready():
        print('[TeleFilter] First run — opening setup wizard...')
    webbrowser.open('http://127.0.0.1:5000')
    app.run(debug=False, port=5000, threaded=True)
