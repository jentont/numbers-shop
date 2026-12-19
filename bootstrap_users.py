"""One-time recovery of exported users on a fresh SQLite volume."""
import json
import logging
from pathlib import Path
import sqlite3

from cryptography.fernet import Fernet, InvalidToken

SNAPSHOT = Path(__file__).with_name("users.snapshot.enc")
MARKER = "users_snapshot_20261218"


def restore_if_empty(path, key):
    # Called after schema migrations, before workers or network listeners start.
    with sqlite3.connect(path, timeout=15) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for table in ("users", "ledger", "orders", "invoices", "reserve", "settings"):
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                logging.info("Existing database, skipping user snapshot")
                return
        if not key:
            logging.warning("Empty database, snapshot skipped: DB_BOOTSTRAP_KEY not set")
            return
        try:
            rows = json.loads(Fernet(key).decrypt(SNAPSHOT.read_bytes()))
        except (ValueError, InvalidToken):
            raise RuntimeError("Invalid user snapshot or DB_BOOTSTRAP_KEY") from None
        conn.executemany("INSERT INTO users(id,username,name,kop,created_at,banned) VALUES(?,?,?,?,?,?)", rows)
        conn.execute("""INSERT INTO ledger(user_id,delta,reason,ref,created_at)
                        SELECT id,kop,'restore','csv',strftime('%s','now') FROM users WHERE kop>0""")
        conn.execute("INSERT INTO settings(key,value) VALUES(?, '1')", (MARKER,))
        if conn.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise RuntimeError("Snapshot integrity check failed")
    logging.info("Restored %s users from encrypted snapshot", len(rows))
