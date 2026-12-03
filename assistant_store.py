"""ذخیره‌ی هشدارهای قیمت و کاربرانی که ربات را Start کرده‌اند (در users.db)."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone

from config_util import DB_PATH

_init_lock = threading.Lock()
_inited = False


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def init():
    global _inited
    with _init_lock:
        if _inited:
            return
        with _conn() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS assistant_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_uid INTEGER NOT NULL,
                group_id TEXT NOT NULL,
                topic_id INTEGER NOT NULL,
                topic_label TEXT NOT NULL DEFAULT '',
                tg_user_id INTEGER NOT NULL,
                tg_user_name TEXT NOT NULL DEFAULT '',
                bot_username TEXT NOT NULL DEFAULT '',
                op TEXT NOT NULL,                 -- above | below
                target REAL NOT NULL,
                base_value REAL,
                created_at TEXT NOT NULL,
                fired_at TEXT,
                fired_value REAL,
                active INTEGER NOT NULL DEFAULT 1
            )''')
            c.execute('CREATE INDEX IF NOT EXISTS idx_alerts_active ON assistant_alerts(active, owner_uid, group_id, topic_id)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_alerts_user ON assistant_alerts(tg_user_id, active)')
            c.execute('''CREATE TABLE IF NOT EXISTS assistant_subscribers (
                bot_username TEXT NOT NULL,
                tg_user_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                PRIMARY KEY (bot_username, tg_user_id)
            )''')
        _inited = True


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def mark_started(bot_username: str, tg_user_id: int):
    init()
    with _conn() as c:
        c.execute('INSERT OR REPLACE INTO assistant_subscribers(bot_username, tg_user_id, started_at) VALUES (?,?,?)',
                  (bot_username.lower(), int(tg_user_id), _now()))


def has_started(bot_username: str, tg_user_id: int) -> bool:
    init()
    with _conn() as c:
        return c.execute('SELECT 1 FROM assistant_subscribers WHERE bot_username=? AND tg_user_id=?',
                         (bot_username.lower(), int(tg_user_id))).fetchone() is not None


def count_active(tg_user_id: int, owner_uid: int) -> int:
    init()
    with _conn() as c:
        return c.execute('SELECT COUNT(*) FROM assistant_alerts WHERE tg_user_id=? AND owner_uid=? AND active=1',
                         (int(tg_user_id), int(owner_uid))).fetchone()[0]


def add_alert(**kw) -> int:
    init()
    with _conn() as c:
        cur = c.execute(
            'INSERT INTO assistant_alerts(owner_uid, group_id, topic_id, topic_label, tg_user_id, tg_user_name, '
            'bot_username, op, target, base_value, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (kw['owner_uid'], kw['group_id'], int(kw['topic_id']), kw.get('topic_label', ''), int(kw['tg_user_id']),
             kw.get('tg_user_name', ''), kw.get('bot_username', '').lower(), kw['op'], float(kw['target']),
             kw.get('base_value'), _now()))
        return cur.lastrowid


def list_user_alerts(tg_user_id: int, active_only: bool = True) -> list[dict]:
    init()
    with _conn() as c:
        rows = c.execute(
            'SELECT * FROM assistant_alerts WHERE tg_user_id=? ' + ('AND active=1 ' if active_only else '') +
            'ORDER BY id DESC LIMIT 30', (int(tg_user_id),)).fetchall()
    return [dict(r) for r in rows]


def delete_alert(alert_id: int, tg_user_id: int) -> bool:
    init()
    with _conn() as c:
        cur = c.execute('UPDATE assistant_alerts SET active=0 WHERE id=? AND tg_user_id=? AND active=1',
                        (int(alert_id), int(tg_user_id)))
        return cur.rowcount > 0


def active_alerts() -> list[dict]:
    init()
    with _conn() as c:
        return [dict(r) for r in c.execute('SELECT * FROM assistant_alerts WHERE active=1').fetchall()]


def mark_fired(alert_id: int, value: float):
    init()
    with _conn() as c:
        c.execute('UPDATE assistant_alerts SET active=0, fired_at=?, fired_value=? WHERE id=?',
                  (_now(), float(value), int(alert_id)))


def owner_alerts(owner_uid: int, limit: int = 50) -> list[dict]:
    init()
    with _conn() as c:
        return [dict(r) for r in c.execute(
            'SELECT * FROM assistant_alerts WHERE owner_uid=? ORDER BY id DESC LIMIT ?',
            (int(owner_uid), int(limit))).fetchall()]
