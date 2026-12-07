"""Lightweight SQLite schema initialization and user_version migrations."""

from __future__ import annotations

import importlib.resources
import sqlite3

SCHEMA_VERSION = 1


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
    elif current > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version ({current}) is newer than supported ({SCHEMA_VERSION})."
        )
