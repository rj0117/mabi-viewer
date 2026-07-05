# -*- coding: utf-8 -*-
"""SQLite 스키마 및 연결 헬퍼"""
import sqlite3
import pathlib

DB_PATH = pathlib.Path(__file__).parent / "mabi.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    site          TEXT NOT NULL,            -- dc / arca / ncafe
    post_no       INTEGER NOT NULL,
    title         TEXT NOT NULL,
    author        TEXT,
    body_html     TEXT,                     -- 본문 HTML (미수집이면 NULL)
    body_text     TEXT,                     -- 검색용 순수 텍스트
    created_at    TEXT,                     -- YYYY-MM-DD HH:MM:SS
    views         INTEGER DEFAULT 0,
    reco          INTEGER DEFAULT 0,
    reply_count   INTEGER DEFAULT 0,        -- 목록에 표시된 댓글 수
    url           TEXT,
    fetched_at    TEXT,                     -- 본문 수집 시각
    comments_fetched_at TEXT,               -- 댓글 마지막 수집 시각
    UNIQUE(site, post_no)
);

CREATE TABLE IF NOT EXISTS comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id    INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    cmt_no     INTEGER NOT NULL,
    author     TEXT,
    content    TEXT,
    created_at TEXT,
    parent_no  INTEGER,                     -- 대댓글이면 부모 댓글 번호
    UNIQUE(post_id, cmt_no)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id);
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init():
    with connect() as con:
        con.executescript(SCHEMA)
        # 기존 DB 마이그레이션: 읽음 표시 컬럼
        cols = [r["name"] for r in con.execute("PRAGMA table_info(posts)")]
        if "read_at" not in cols:
            con.execute("ALTER TABLE posts ADD COLUMN read_at TEXT")


def set_meta(con, key: str, value: str):
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_meta(con, key: str):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None
