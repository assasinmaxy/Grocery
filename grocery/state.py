"""In-memory/SQLite state: message buffer, runs, manifest."""
from __future__ import annotations
import sqlite3, json, time
from pathlib import Path
from typing import List, Dict, Optional

class State:
    def __init__(self, db_path: str = "grocery.sqlite"):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init()

    def _init(self):
        c = self.conn
        c.execute("""CREATE TABLE IF NOT EXISTS profile_refs(
            chat_id INTEGER PRIMARY KEY, message_id INTEGER, file_id TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS profile_docs(
            chat_id INTEGER, message_id INTEGER, file_id TEXT, ts REAL,
            PRIMARY KEY(chat_id, message_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS messages(
            chat_id INTEGER, message_id INTEGER, author TEXT, text TEXT, ts REAL,
            edited INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, PRIMARY KEY(chat_id, message_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS runs(
            run_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, ts REAL, trigger TEXT,
            status TEXT, mode TEXT, total REAL, links TEXT, warnings TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, run_id INTEGER, position TEXT,
            level TEXT, text TEXT, answer TEXT, ts REAL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS preflights(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, ts REAL,
            run_date TEXT, product_id TEXT, name TEXT, result TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS reminders(
            chat_id INTEGER, run_date TEXT, kind TEXT, ts REAL,
            PRIMARY KEY(chat_id, run_date, kind))""")
        c.execute("""CREATE TABLE IF NOT EXISTS kv(
            chat_id INTEGER, key TEXT, value TEXT, PRIMARY KEY(chat_id, key))""")
        c.execute("""CREATE TABLE IF NOT EXISTS msg_ids(
            chat_id INTEGER, message_id INTEGER, ts REAL, PRIMARY KEY(chat_id, message_id))""")
        # migrate existing preflights table if run_date column missing
        cols = {r[1] for r in c.execute("PRAGMA table_info(preflights)").fetchall()}
        if "run_date" not in cols:
            c.execute("ALTER TABLE preflights ADD COLUMN run_date TEXT")
        c.commit()

    def save_message(self, chat_id: int, message_id: int, author: str, text: str, edited=False, deleted=False):
        if not (text or "").strip() and not deleted:
            return
        self.conn.execute("""INSERT INTO messages(chat_id,message_id,author,text,ts,edited,deleted)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET
            author=excluded.author, text=excluded.text, edited=excluded.edited, deleted=excluded.deleted""",
            (chat_id, message_id, author, text, time.time(), int(edited), int(deleted)))
        self.conn.commit()

    def get_messages(self, chat_id: int, since_ts: Optional[float] = None) -> List[Dict]:
        q = "SELECT * FROM messages WHERE chat_id=? AND deleted=0 AND TRIM(COALESCE(text, '')) != ''"
        args = [chat_id]
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(since_ts)
        q += " ORDER BY ts"
        return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def mark_message_deleted(self, chat_id: int, message_id: int):
        self.conn.execute("UPDATE messages SET deleted=1 WHERE chat_id=? AND message_id=?",
                          (chat_id, message_id))
        self.conn.commit()

    def clear_messages(self, chat_id: int):
        self.conn.execute("UPDATE messages SET deleted=1 WHERE chat_id=?", (chat_id,))
        self.conn.commit()

    def add_preflight(self, chat_id: int, product_id: str, name, result: str, run_date: str = ""):
        self.conn.execute(
            "INSERT INTO preflights(chat_id,ts,run_date,product_id,name,result) VALUES(?,?,?,?,?,?)",
            (chat_id, time.time(), run_date, product_id, name, result),
        )
        self.conn.commit()

    def has_preflight(self, chat_id: int, run_date: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM preflights WHERE chat_id=? AND run_date=? LIMIT 1",
            (chat_id, run_date),
        ).fetchone()
        return row is not None

    def add_profile_doc(self, chat_id: int, message_id: int, file_id: str):
        """Remember every profile.yaml message sent to the chat (for cleanup)."""
        if not message_id:
            return
        self.conn.execute(
            "INSERT INTO profile_docs(chat_id,message_id,file_id,ts) VALUES(?,?,?,?)"
            " ON CONFLICT(chat_id,message_id) DO UPDATE SET file_id=excluded.file_id",
            (chat_id, message_id, file_id, time.time()),
        )
        self.conn.commit()

    def list_profile_docs(self, chat_id: int) -> List[Dict]:
        rows = self.conn.execute(
            "SELECT message_id, file_id FROM profile_docs WHERE chat_id=? ORDER BY ts", (chat_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def remove_profile_doc(self, chat_id: int, message_id: int):
        self.conn.execute("DELETE FROM profile_docs WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        self.conn.commit()

    def set_profile_ref(self, chat_id: int, message_id: int, file_id: str):
        self.conn.execute(
            "INSERT INTO profile_refs(chat_id,message_id,file_id) VALUES(?,?,?)"
            " ON CONFLICT(chat_id) DO UPDATE SET message_id=excluded.message_id, file_id=excluded.file_id",
            (chat_id, message_id, file_id),
        )
        self.conn.commit()

    def get_profile_ref(self, chat_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT message_id, file_id FROM profile_refs WHERE chat_id=?", (chat_id,)
        ).fetchone()
        return dict(row) if row else None

    def clear_profile_ref(self, chat_id: int):
        self.conn.execute("DELETE FROM profile_refs WHERE chat_id=?", (chat_id,))
        self.conn.commit()

    def mark_reminder(self, chat_id: int, run_date: str, kind: str) -> bool:
        """Remember that a reminder was sent; returns False if it was already sent."""
        row = self.conn.execute(
            "SELECT 1 FROM reminders WHERE chat_id=? AND run_date=? AND kind=?",
            (chat_id, run_date, kind),
        ).fetchone()
        if row is not None:
            return False
        self.conn.execute(
            "INSERT INTO reminders(chat_id, run_date, kind, ts) VALUES(?,?,?,?)",
            (chat_id, run_date, kind, time.time()),
        )
        self.conn.commit()
        return True

    def set_kv(self, chat_id: int, key: str, value):
        self.conn.execute(
            "INSERT INTO kv(chat_id,key,value) VALUES(?,?,?) ON CONFLICT(chat_id,key) DO UPDATE SET value=excluded.value",
            (chat_id, key, json.dumps(value, ensure_ascii=False)),
        )
        self.conn.commit()

    def get_kv(self, chat_id: int, key: str, default=None):
        row = self.conn.execute("SELECT value FROM kv WHERE chat_id=? AND key=?", (chat_id, key)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except Exception:
            return default

    def del_kv(self, chat_id: int, key: str):
        self.conn.execute("DELETE FROM kv WHERE chat_id=? AND key=?", (chat_id, key))
        self.conn.commit()

    def add_msg_id(self, chat_id: int, message_id):
        if not message_id:
            return
        self.conn.execute("INSERT OR IGNORE INTO msg_ids(chat_id,message_id,ts) VALUES(?,?,?)",
                          (chat_id, int(message_id), time.time()))
        self.conn.commit()

    def get_msg_ids(self, chat_id: int) -> List[int]:
        rows = self.conn.execute("SELECT message_id FROM msg_ids WHERE chat_id=? ORDER BY ts", (chat_id,)).fetchall()
        return [r[0] for r in rows]

    def clear_msg_ids(self, chat_id: int):
        self.conn.execute("DELETE FROM msg_ids WHERE chat_id=?", (chat_id,))
        self.conn.commit()

    def get_user_message_ids(self, chat_id: int) -> List[int]:
        """Real (non-synthetic) chat message ids stored in the wish buffer, for all authors."""
        rows = self.conn.execute(
            "SELECT message_id FROM messages WHERE chat_id=? AND message_id>0 AND message_id<900000 ORDER BY ts",
            (chat_id,)).fetchall()
        return [r[0] for r in rows]

    def chat_ids(self):
        rows = self.conn.execute("SELECT DISTINCT chat_id FROM messages UNION SELECT DISTINCT chat_id FROM runs").fetchall()
        return [r[0] for r in rows]

    def add_run(self, chat_id, trigger, status, mode=None, total=None, links=None, warnings=None) -> int:
        cur = self.conn.execute("INSERT INTO runs(chat_id,ts,trigger,status,mode,total,links,warnings) VALUES(?,?,?,?,?,?,?,?)",
            (chat_id, time.time(), trigger, status, mode, total, json.dumps(links or []), json.dumps(warnings or [])))
        self.conn.commit()
        return cur.lastrowid
