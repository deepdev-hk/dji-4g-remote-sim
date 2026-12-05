"""SQLite 存储：事件、消息、通话详单、命令幂等缓存。

对应技术方案 §14 数据模型。单写者 + WAL；线程安全。
正文以明文存（原型）；产品化需按 §15 做字段级加密。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL, name TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commands(
  id TEXT PRIMARY KEY, result TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, direction TEXT NOT NULL,
  peer TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'received',
  otp_code TEXT, otp_confidence REAL,
  pdu_hash TEXT, sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sms_segments(
  sender TEXT NOT NULL, ref INTEGER NOT NULL, total INTEGER NOT NULL,
  seq INTEGER NOT NULL, text TEXT NOT NULL, received_at TEXT NOT NULL,
  PRIMARY KEY (sender, ref, total, seq)
);
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, direction TEXT NOT NULL, peer TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'IDLE', started_at TEXT NOT NULL,
  ended_at TEXT, cause TEXT
);
CREATE TABLE IF NOT EXISTS call_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT NOT NULL,
  type TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voicemails(
  id TEXT PRIMARY KEY, call_id TEXT NOT NULL, audio_path TEXT,
  transcript TEXT, retention_until TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)

    # ---- 事件 ----
    def append_event(self, type_: str, name: str, session_id: str,
                     body: dict, created_at: str) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events(type,name,session_id,body,created_at)"
                " VALUES(?,?,?,?,?)",
                (type_, name, session_id, json.dumps(body, ensure_ascii=False), created_at))
            self._db.commit()
            return cur.lastrowid

    def events_after(self, seq: int, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq,type,name,session_id,body,created_at FROM events"
                " WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit)).fetchall()
        return [dict(r) for r in rows]

    def last_seq(self) -> int:
        with self._lock:
            r = self._db.execute("SELECT MAX(seq) AS m FROM events").fetchone()
        return r["m"] or 0

    # ---- 命令幂等 ----
    def get_command(self, cmd_id: str, ttl_sec: int = 86400) -> dict | None:
        with self._lock:
            r = self._db.execute(
                "SELECT result,created_at FROM commands WHERE id=?", (cmd_id,)).fetchone()
        if not r:
            return None
        if time.time() - r["created_at"] > ttl_sec:
            return None
        return json.loads(r["result"])

    def put_command(self, cmd_id: str, result: dict) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO commands(id,result,created_at) VALUES(?,?,?)",
                (cmd_id, json.dumps(result, ensure_ascii=False), time.time()))
            self._db.commit()

    # ---- 短信 ----
    def save_message(self, **kw) -> None:
        cols = ",".join(kw)
        with self._lock:
            self._db.execute(
                f"INSERT OR REPLACE INTO messages({cols}) VALUES({','.join('?'*len(kw))})",
                tuple(kw.values()))
            self._db.commit()

    def save_segment(self, sender, ref, total, seq, text, received_at) -> bool:
        """返回 True=新分段；False=重复。"""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO sms_segments(sender,ref,total,seq,text,received_at)"
                " VALUES(?,?,?,?,?,?)", (sender, ref, total, seq, text, received_at))
            self._db.commit()
            return cur.rowcount == 1

    def get_segments(self, sender, ref, total) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq,text FROM sms_segments WHERE sender=? AND ref=? AND total=?"
                " ORDER BY seq", (sender, ref, total)).fetchall()
        return [dict(r) for r in rows]

    def clear_segments(self, sender, ref, total) -> None:
        with self._lock:
            self._db.execute(
                "DELETE FROM sms_segments WHERE sender=? AND ref=? AND total=?",
                (sender, ref, total))
            self._db.commit()

    def update_message_status(self, msg_id: str, status: str) -> None:
        with self._lock:
            self._db.execute("UPDATE messages SET status=? WHERE id=?", (status, msg_id))
            self._db.commit()

    def delete_message(self, msg_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM messages WHERE id=?", (msg_id,))
            self._db.commit()

    # ---- 通话 ----
    def save_call(self, **kw) -> None:
        cols = ",".join(kw)
        with self._lock:
            self._db.execute(
                f"INSERT OR REPLACE INTO calls({cols}) VALUES({','.join('?'*len(kw))})",
                tuple(kw.values()))
            self._db.commit()

    def append_call_event(self, call_id, type_, payload, created_at) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO call_events(call_id,type,payload,created_at) VALUES(?,?,?,?)",
                (call_id, type_, json.dumps(payload, ensure_ascii=False), created_at))
            self._db.commit()

    # ---- 答录机 ----
    def save_voicemail(self, **kw) -> None:
        cols = ",".join(kw)
        with self._lock:
            self._db.execute(
                f"INSERT OR REPLACE INTO voicemails({cols}) VALUES({','.join('?'*len(kw))})",
                tuple(kw.values()))
            self._db.commit()

    # ---- kv ----
    def kv_get(self, key: str, default=None):
        with self._lock:
            r = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def kv_put(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",
                             (key, value))
            self._db.commit()
