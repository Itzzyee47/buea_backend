"""What the studio remembers besides its files: people, who owns what, earlier versions, and who did what.

One SQLite file, studio.db, beside the content. The current levels, places and model list stay JSON files; every save
also puts a copy in `versions`, so an earlier one can be brought back and a deleted level can be restored.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

KEEP_VERSIONS = 20
BIN_DAYS = 30
STATES = ("private", "link", "published")     # only the owner | anyone with the address | listed for everyone

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, google_sub TEXT UNIQUE NOT NULL, email TEXT NOT NULL, name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'builder' CHECK (role IN ('builder', 'admin')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')), created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at TEXT NOT NULL);
-- owner_id NULL: made with the shared password, before there was an admin account, who then gets it.
-- published_n: the version everyone else sees while the level is published.
CREATE TABLE IF NOT EXISTS levels (
  world TEXT NOT NULL, id TEXT NOT NULL, owner_id INTEGER REFERENCES users(id),
  state TEXT NOT NULL DEFAULT 'private' CHECK (state IN ('private', 'link', 'published')),
  waiting INTEGER NOT NULL DEFAULT 0, published_n INTEGER, created_at TEXT NOT NULL, deleted_at TEXT,
  PRIMARY KEY (world, id));
CREATE TABLE IF NOT EXISTS versions (
  n INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, world TEXT NOT NULL, item TEXT NOT NULL,
  user_id INTEGER, via TEXT NOT NULL, at TEXT NOT NULL, content TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS versions_item ON versions (kind, world, item, n);
-- entry: the model's line of the library while it is in the bin
CREATE TABLE IF NOT EXISTS assets (
  id TEXT PRIMARY KEY, owner_id INTEGER REFERENCES users(id), entry TEXT, deleted_at TEXT);
CREATE TABLE IF NOT EXISTS activity (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, user_id INTEGER, via TEXT NOT NULL, action TEXT NOT NULL,
  item TEXT NOT NULL, name TEXT NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS activity_user ON activity (user_id, id);
CREATE TRIGGER IF NOT EXISTS activity_no_update BEFORE UPDATE ON activity BEGIN SELECT RAISE(ABORT, 'the activity record is append-only'); END;
CREATE TRIGGER IF NOT EXISTS activity_no_delete BEFORE DELETE ON activity BEGIN SELECT RAISE(ABORT, 'the activity record is append-only'); END;
-- a link the admin gives to somebody. Works once, also while sign-up is closed. Only its hash is kept.
CREATE TABLE IF NOT EXISTS invites (
  id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT UNIQUE NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL, user_id INTEGER REFERENCES users(id), used_at TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Columns added since the first version of the database.
# max_levels, max_mb: this person's own limits (NULL: the site's). note: why the admin sent the level back.
# sessions: when it began, when it was last used, and a name for the browser, such as "Chrome on Windows".
ADDED = (("users", "max_levels", "INTEGER"), ("users", "max_mb", "INTEGER"), ("levels", "note", "TEXT"),
         ("sessions", "created_at", "TEXT"), ("sessions", "seen_at", "TEXT"), ("sessions", "device", "TEXT"))
DELETED = "deleted:"            # how the google_sub of a deleted account begins

_path: Path | None = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


def init(path: Path) -> None:
    global _path
    _path = path
    with db() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        for table, column, kind in ADDED:
            if column not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        # sessions from before those columns lasted 30 days; they count as used just now, so nobody is signed out by this
        for r in c.execute("SELECT token_hash, expires_at FROM sessions WHERE created_at IS NULL").fetchall():
            began = (datetime.fromisoformat(r["expires_at"]) - timedelta(days=30)).isoformat(timespec="seconds")
            c.execute("UPDATE sessions SET created_at = ?, seen_at = ? WHERE token_hash = ?", (began, now(), r["token_hash"]))


@contextmanager
def db():
    """One connection per piece of work. Everything in the block is saved together, or not at all."""
    c = sqlite3.connect(_path, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        with c:
            yield c
    finally:
        c.close()


# --------------------------------------------------------------------------- activity
def log(c, who: dict, action: str, item: str = "", name: str = "", detail: str = "") -> None:
    """who: { id, via }. The person's name is looked up when the record is read, so it is kept in one place only."""
    c.execute("INSERT INTO activity (at, user_id, via, action, item, name, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (now(), who["id"], who["via"], action, item, name, detail))


# --------------------------------------------------------------------------- versions
def add_version(c, who: dict, kind: str, world: str, item: str, content: dict) -> int:
    n = c.execute("INSERT INTO versions (kind, world, item, user_id, via, at, content) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (kind, world, item, who["id"], who["via"], now(), json.dumps(content, separators=(",", ":")))).lastrowid
    c.execute("""DELETE FROM versions WHERE kind = ? AND world = ? AND item = ?
                 AND n NOT IN (SELECT n FROM versions WHERE kind = ? AND world = ? AND item = ? ORDER BY n DESC LIMIT ?)
                 AND NOT (kind = 'level' AND n IN (SELECT published_n FROM levels WHERE world = ? AND id = ? AND published_n IS NOT NULL))""",
              (kind, world, item) * 2 + (KEEP_VERSIONS, world, item))
    return n


def latest(c, kind: str, world: str, item: str):
    return c.execute("SELECT * FROM versions WHERE kind = ? AND world = ? AND item = ? ORDER BY n DESC LIMIT 1",
                     (kind, world, item)).fetchone()


def version(c, kind: str, world: str, item: str, n):
    return c.execute("SELECT * FROM versions WHERE kind = ? AND world = ? AND item = ? AND n = ?",
                     (kind, world, item, n)).fetchone()


# --------------------------------------------------------------------------- levels
def level_row(c, world: str, level_id: str):
    return c.execute("SELECT * FROM levels WHERE world = ? AND id = ?", (world, level_id)).fetchone()


# --------------------------------------------------------------------------- settings, and the last backup
def get_meta(c, key: str):
    r = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(r["value"]) if r else None


def set_meta(c, key: str, value) -> None:
    c.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
