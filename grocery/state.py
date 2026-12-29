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
        c.execute("""CREATE TABLE IF NOT EXISTS messages(
            chat_id INTEGER, message_id INTEGER, author TEXT, text TEXT, ts REAL,
            edited INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, PRIMARY KEY(chat_id, message_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS runs(
            run_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, ts REAL, trigger TEXT,
            status TEXT, mode TEXT, total REAL, links TEXT, warnings TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, run_id INTEGER, position TEXT,
            level TEXT, text TEXT, answer TEXT, ts REAL)""")
        c.commit()

    def save_message(self, chat_id: int, message_id: int, author: str, text: str, edited=False, deleted=False):
        self.conn.execute("""INSERT INTO messages(chat_id,message_id,author,text,ts,edited,deleted)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET
            author=excluded.author, text=excluded.text, edited=excluded.edited, deleted=excluded.deleted""",
            (chat_id, message_id, author, text, time.time(), int(edited), int(deleted)))
        self.conn.commit()

    def get_messages(self, chat_id: int, since_ts: Optional[float] = None) -> List[Dict]:
        q = "SELECT * FROM messages WHERE chat_id=? AND deleted=0"
        args = [chat_id]
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(since_ts)
        q += " ORDER BY ts"
        return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def clear_messages(self, chat_id: int):
        self.conn.execute("UPDATE messages SET deleted=1 WHERE chat_id=?", (chat_id,))
        self.conn.commit()

    def add_preflight(self, chat_id: int, product_id: str, name, result: str):
        self.conn.execute("""CREATE TABLE IF NOT EXISTS preflights(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, ts REAL,
            product_id TEXT, name TEXT, result TEXT)""")
        self.conn.execute("INSERT INTO preflights(chat_id,ts,product_id,name,result) VALUES(?,?,?,?,?)",
                          (chat_id, time.time(), product_id, name, result))
        self.conn.commit()

    def chat_ids(self):
        rows = self.conn.execute("SELECT DISTINCT chat_id FROM messages UNION SELECT DISTINCT chat_id FROM runs").fetchall()
        return [r[0] for r in rows]

    def add_run(self, chat_id, trigger, status, mode=None, total=None, links=None, warnings=None) -> int:
        cur = self.conn.execute("INSERT INTO runs(chat_id,ts,trigger,status,mode,total,links,warnings) VALUES(?,?,?,?,?,?,?,?)",
            (chat_id, time.time(), trigger, status, mode, total, json.dumps(links or []), json.dumps(warnings or [])))
        self.conn.commit()
        return cur.lastrowid
