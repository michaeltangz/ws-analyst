from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')
    return con


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS retailers (
            id INTEGER PRIMARY KEY,
            key TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            website TEXT NOT NULL,
            is_us INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS pages_visited (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            url TEXT NOT NULL,
            visited_at TEXT NOT NULL,
            http_status INTEGER,
            screenshot_path TEXT,
            html_path TEXT,
            blocked INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );

        CREATE TABLE IF NOT EXISTS discovered_pages (
            id INTEGER PRIMARY KEY,
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            url TEXT NOT NULL,
            label TEXT NOT NULL,
            discovered_at TEXT NOT NULL,
            last_ok_at TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            depth INTEGER,
            source TEXT NOT NULL DEFAULT 'browser-use',
            UNIQUE(retailer_id, url)
        );

        CREATE TABLE IF NOT EXISTS llm_calls (
            id INTEGER PRIMARY KEY,
            run_id INTEGER REFERENCES runs(id),
            purpose TEXT NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_write_tokens INTEGER,
            cost_usd REAL,
            created_at TEXT NOT NULL
        );
        """
    )
    con.commit()


def upsert_retailers(con: sqlite3.Connection, retailers: dict[str, dict[str, Any]]) -> dict[str, int]:
    ids: dict[str, int] = {}
    for key, site in retailers.items():
        con.execute(
            """
            INSERT INTO retailers(key, name, website, is_us) VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET name=excluded.name, website=excluded.website, is_us=excluded.is_us
            """,
            (key, site['name'], site['website'], 1 if site.get('is_us') else 0),
        )
        row = con.execute('SELECT id FROM retailers WHERE key=?', (key,)).fetchone()
        ids[key] = int(row['id'])
    con.commit()
    return ids


def create_run(con: sqlite3.Connection, notes: str = '') -> int:
    cur = con.execute(
        'INSERT INTO runs(started_at, status, notes) VALUES (?, ?, ?)',
        (utc_now(), 'running', notes),
    )
    con.commit()
    return int(cur.lastrowid)


def finish_run(con: sqlite3.Connection, run_id: int, status: str, notes: str = '') -> None:
    con.execute(
        'UPDATE runs SET finished_at=?, status=?, notes=? WHERE id=?',
        (utc_now(), status, notes, run_id),
    )
    con.commit()


def insert_page_visit(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    url: str,
    http_status: int | None,
    screenshot_path: str | None,
    html_path: str | None,
    blocked: bool,
    error: str | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO pages_visited(run_id, retailer_id, url, visited_at, http_status, screenshot_path, html_path, blocked, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, retailer_id, url, utc_now(), http_status, screenshot_path, html_path, 1 if blocked else 0, error),
    )
    con.commit()
    return int(cur.lastrowid)


def upsert_discovered_page(
    con: sqlite3.Connection,
    retailer_id: int,
    url: str,
    label: str,
    depth: int | None = None,
    source: str = 'browser-use',
) -> None:
    now = utc_now()
    con.execute(
        """
        INSERT INTO discovered_pages(retailer_id, url, label, discovered_at, last_ok_at, active, depth, source)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT(retailer_id, url) DO UPDATE SET
            label=excluded.label,
            last_ok_at=excluded.last_ok_at,
            active=1,
            depth=excluded.depth,
            source=excluded.source
        """,
        (retailer_id, url, label[:300], now, now, depth, source),
    )
    con.commit()


def insert_llm_call(
    con: sqlite3.Connection,
    run_id: int | None,
    purpose: str,
    model: str,
    usage: dict[str, int],
    cost_usd: float | None,
) -> None:
    con.execute(
        """
        INSERT INTO llm_calls(run_id, purpose, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            purpose,
            model,
            usage.get('input'),
            usage.get('output'),
            usage.get('cache_read'),
            usage.get('cache_write'),
            cost_usd,
            utc_now(),
        ),
    )
    con.commit()
