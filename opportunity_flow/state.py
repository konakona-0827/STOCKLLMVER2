"""Separate SQLite ledger with per-material-change claims, errors and usage."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from .common import canonical, digest
from .review import PROMPT_VERSION, ROLE_TASKS, RULES
from .skill_profile import load_profile


class Ledger:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.db = sqlite3.connect(self.folder/"flow.sqlite3",timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS reviews (key TEXT PRIMARY KEY, status TEXT NOT NULL,
                updated REAL NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cycles (id INTEGER PRIMARY KEY, at TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, at TEXT NOT NULL, role TEXT NOT NULL,
                status TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS feed_events (id INTEGER PRIMARY KEY, at TEXT NOT NULL,
                kind TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS handoffs (decision_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                payload TEXT NOT NULL, report TEXT);
            CREATE TABLE IF NOT EXISTS trading_skill_profiles (identity TEXT PRIMARY KEY,
                metadata TEXT NOT NULL,source_text TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS execution_paths (
                packet_id TEXT NOT NULL,symbol TEXT NOT NULL,stage TEXT NOT NULL,reason TEXT NOT NULL,
                first_at TEXT NOT NULL,last_at TEXT NOT NULL,route_id TEXT,data TEXT NOT NULL,
                observations INTEGER NOT NULL,PRIMARY KEY(packet_id,stage,reason));
        """)
        profile=load_profile()
        if profile.enabled:
            self.db.execute('INSERT OR IGNORE INTO trading_skill_profiles VALUES (?,?,?)',
                (profile.cache_identity,canonical(profile.metadata),profile.source_text))
        self.db.commit()

    def close(self):
        self.db.close()

    def key(self, candidate, model):
        key=[candidate["material_key"],model,PROMPT_VERSION,ROLE_TASKS,RULES]
        profile=load_profile()
        if profile.enabled:key.append(profile.cache_identity)
        return digest(key)

    def lookup(self,key,now,p):
        row = self.db.execute("SELECT status,updated,data FROM reviews WHERE key=?",(key,)).fetchone()
        if not row:
            return None
        status, updated, data = row
        ttl = (p["review_max_age_seconds"] if status == "VALID" else
               p["model_timeout_seconds"]*2+60 if status == "IN_FLIGHT" else p["failed_review_retry_seconds"])
        if 0 <= now-updated < ttl:
            return dict(status=status,data=json.loads(data),updated=updated)
        return None

    def claim(self,key,now,p):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.lookup(key,now,p):
                self.db.rollback()
                return False
            self.db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?,?,?)",(key,"IN_FLIGHT",now,"{}"))
            self.db.commit()
            return True
        except BaseException:
            self.db.rollback()
            raise

    def finish(self,key,status,now,data):
        self.db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?,?,?)",(key,status,now,canonical(data)))
        self.db.commit()

    def call(self,at,role,status,data):
        profile=load_profile()
        if profile.enabled:data=dict(data,trading_skill=data.get('trading_skill',profile.metadata))
        self.db.execute("INSERT INTO calls(at,role,status,data) VALUES (?,?,?,?)",(at,role,status,canonical(data)))
        self.db.commit()

    def cycle(self,at,data):
        cur = self.db.execute("INSERT INTO cycles(at,data) VALUES (?,?)",(at,canonical(data)))
        self.db.commit()
        return cur.lastrowid

    def history(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM cycles ORDER BY id")]

    def feed(self,at,kind,data):
        self.db.execute("INSERT INTO feed_events(at,kind,data) VALUES (?,?,?)",(at,kind,canonical(data)))
        self.db.commit()

    def claim_handoff(self,ids,payload):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            if any(self.db.execute('SELECT 1 FROM handoffs WHERE decision_id=?',(i,)).fetchone() for i in ids):
                self.db.rollback();return False
            for i in ids:self.db.execute('INSERT INTO handoffs VALUES (?,?,?,NULL)',(i,'PREPARED',canonical(payload)))
            self.db.commit();return True
        except BaseException:
            self.db.rollback();raise

    def finish_handoff(self,ids,report):
        for i in ids:self.db.execute('UPDATE handoffs SET status=?,report=? WHERE decision_id=?',
            (report.get('status','RECORDED'),canonical(report),i))
        self.db.commit()
