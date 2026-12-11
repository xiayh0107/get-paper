"""Lightweight SQLite schema initialization and user_version migrations."""

from __future__ import annotations

import importlib.resources
import sqlite3

SCHEMA_VERSION = 4

MIGRATION_V1_TO_V2 = """
CREATE TABLE IF NOT EXISTS paper_fulltexts (
  paper_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'none',
  access_type TEXT NOT NULL DEFAULT 'none',
  content_format TEXT NOT NULL DEFAULT 'none',
  local_path TEXT,
  pdf_path TEXT,
  sha256 TEXT,
  char_count INTEGER NOT NULL DEFAULT 0,
  entitlement_note TEXT NOT NULL DEFAULT '',
  fetched_at TEXT NOT NULL,
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_paper_fulltexts_status ON paper_fulltexts(status);
"""


MIGRATION_V3_TO_V4 = """
CREATE TABLE IF NOT EXISTS verification_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id TEXT NOT NULL,
  citekey TEXT NOT NULL DEFAULT '',
  doi TEXT,
  attempted_url TEXT,
  candidate_urls_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  reason TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(paper_id, attempted_url),
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_verification_queue_status ON verification_queue(status);
"""


def _ensure_pdf_path_column(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_fulltexts)").fetchall()}
    if "pdf_path" not in cols:
        conn.execute("ALTER TABLE paper_fulltexts ADD COLUMN pdf_path TEXT;")


def load_schema_sql() -> str:
    return (
        importlib.resources.files("get_paper.db").joinpath("schema.sql").read_text(encoding="utf-8")
    )


def apply_migrations(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = ON;")
    current = conn.execute("PRAGMA user_version;").fetchone()[0]
    if current == 0:
        conn.executescript(load_schema_sql())
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.commit()
    elif current == 1:
        conn.executescript(MIGRATION_V1_TO_V2)
        _ensure_pdf_path_column(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.commit()
    elif current == 2:
        _ensure_pdf_path_column(conn)
        conn.executescript(MIGRATION_V3_TO_V4)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.commit()
    elif current == 3:
        conn.executescript(MIGRATION_V3_TO_V4)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.commit()
    elif current > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version ({current}) is newer than supported ({SCHEMA_VERSION})."
        )
