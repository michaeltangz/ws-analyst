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
    init_milestone3_schema(con)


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


def init_milestone3_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY,
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            product_url TEXT,
            product_code TEXT,
            name TEXT NOT NULL,
            brand TEXT,
            sku TEXT,
            gtin_raw TEXT,
            gtin13 TEXT,
            mpn TEXT,
            price REAL,
            currency TEXT,
            availability TEXT,
            source TEXT NOT NULL CHECK(source IN ('jsonld', 'manual_csv')),
            jsonld_json TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            UNIQUE(retailer_id, product_url)
        );

        CREATE TABLE IF NOT EXISTS price_observations (
            id INTEGER PRIMARY KEY,
            run_id INTEGER REFERENCES runs(id),
            product_id INTEGER NOT NULL REFERENCES products(id),
            price_incl_gst REAL,
            availability TEXT,
            observed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS promotions (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            page_id INTEGER REFERENCES pages_visited(id),
            source_page_url TEXT NOT NULL,
            product_id INTEGER REFERENCES products(id),
            product_name TEXT NOT NULL,
            brand TEXT,
            barcode TEXT,
            product_url TEXT,
            regular_price REAL,
            sale_price REAL,
            discount_text TEXT,
            discount_percent REAL,
            promo_text TEXT,
            start_date TEXT,
            end_date TEXT,
            currency TEXT,
            evidence_text TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            page_id INTEGER REFERENCES pages_visited(id),
            source_page_url TEXT NOT NULL,
            name TEXT NOT NULL,
            service_type TEXT,
            summary TEXT,
            url TEXT,
            price_text TEXT,
            evidence_text TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS product_matches (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            competitor_product_id INTEGER NOT NULL REFERENCES products(id),
            ws_product_id INTEGER REFERENCES products(id),
            method TEXT NOT NULL CHECK(method IN ('barcode', 'mpn', 'name')),
            confidence REAL NOT NULL,
            status TEXT NOT NULL,
            evidence TEXT,
            reviewed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS extraction_rejects (
            id INTEGER PRIMARY KEY,
            run_id INTEGER REFERENCES runs(id),
            retailer_id INTEGER REFERENCES retailers(id),
            source_page_url TEXT,
            stage TEXT NOT NULL,
            error TEXT NOT NULL,
            raw_response_path TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            parent_id INTEGER REFERENCES categories(id)
        );

        CREATE TABLE IF NOT EXISTS retailer_category_map (
            id INTEGER PRIMARY KEY,
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            category_id INTEGER REFERENCES categories(id),
            retailer_category_path TEXT NOT NULL,
            retailer_category_url TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    con.commit()


def insert_extraction_reject(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    source_page_url: str,
    stage: str,
    error: str,
    raw_response_path: str | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO extraction_rejects(run_id, retailer_id, source_page_url, stage, error, raw_response_path, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, retailer_id, source_page_url, stage, error[:2000], raw_response_path, utc_now()),
    )
    con.commit()
    return int(cur.lastrowid)


def insert_promotion(con: sqlite3.Connection, run_id: int, retailer_id: int, page_id: int, item: dict[str, Any]) -> int:
    cur = con.execute(
        """
        INSERT INTO promotions(
            run_id, retailer_id, page_id, source_page_url, product_id, product_name, brand, barcode, product_url,
            regular_price, sale_price, discount_text, discount_percent, promo_text, start_date, end_date,
            currency, evidence_text, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            retailer_id,
            page_id,
            item.get('source_page_url'),
            item.get('product_id'),
            item.get('product_name') or '',
            item.get('brand'),
            item.get('barcode'),
            item.get('product_url'),
            item.get('regular_price'),
            item.get('sale_price'),
            item.get('discount_text'),
            item.get('discount_percent'),
            item.get('promo_text'),
            item.get('start_date'),
            item.get('end_date'),
            item.get('currency'),
            item.get('evidence_text'),
            utc_now(),
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def update_promotion_product(con: sqlite3.Connection, promotion_id: int, product_id: int) -> None:
    con.execute('UPDATE promotions SET product_id=? WHERE id=?', (product_id, promotion_id))
    con.commit()


def insert_service(con: sqlite3.Connection, run_id: int, retailer_id: int, page_id: int, source_page_url: str, item: dict[str, Any]) -> int:
    cur = con.execute(
        """
        INSERT INTO services(run_id, retailer_id, page_id, source_page_url, name, service_type, summary, url, price_text, evidence_text, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            retailer_id,
            page_id,
            source_page_url,
            item.get('name') or '',
            item.get('service_type'),
            item.get('summary'),
            item.get('url'),
            item.get('price_text'),
            item.get('evidence_text'),
            utc_now(),
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def upsert_product(con: sqlite3.Connection, retailer_id: int, item: dict[str, Any]) -> int:
    now = utc_now()
    product_url = item.get('product_url')
    existing = None
    if product_url:
        existing = con.execute(
            'SELECT id, first_seen_at FROM products WHERE retailer_id=? AND product_url=?',
            (retailer_id, product_url),
        ).fetchone()
    if existing is None and item.get('gtin13'):
        existing = con.execute(
            'SELECT id, first_seen_at FROM products WHERE retailer_id=? AND gtin13=? AND product_url IS NULL',
            (retailer_id, item.get('gtin13')),
        ).fetchone()
    values = (
        retailer_id,
        product_url,
        item.get('product_code'),
        item.get('name') or '',
        item.get('brand'),
        item.get('sku'),
        item.get('gtin_raw'),
        item.get('gtin13'),
        item.get('mpn'),
        item.get('price'),
        item.get('currency'),
        item.get('availability'),
        item.get('source'),
        item.get('jsonld_json'),
        now,
    )
    if existing:
        product_id = int(existing['id'] if isinstance(existing, sqlite3.Row) else existing[0])
        con.execute(
            """
            UPDATE products SET product_url=?, product_code=?, name=?, brand=?, sku=?, gtin_raw=?, gtin13=?, mpn=?,
                price=?, currency=?, availability=?, source=?, jsonld_json=?, last_seen_at=?
            WHERE id=?
            """,
            values[1:] + (product_id,),
        )
    else:
        cur = con.execute(
            """
            INSERT INTO products(retailer_id, product_url, product_code, name, brand, sku, gtin_raw, gtin13, mpn,
                price, currency, availability, source, jsonld_json, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values + (now,),
        )
        product_id = int(cur.lastrowid)
    con.commit()
    return product_id


def insert_price_observation(
    con: sqlite3.Connection,
    run_id: int | None,
    product_id: int,
    price_incl_gst: float | None,
    availability: str | None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO price_observations(run_id, product_id, price_incl_gst, availability, observed_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (run_id, product_id, price_incl_gst, availability, utc_now()),
    )
    con.commit()
    return int(cur.lastrowid)


def insert_product_match(
    con: sqlite3.Connection,
    run_id: int,
    competitor_product_id: int,
    ws_product_id: int | None,
    method: str,
    confidence: float,
    status: str,
    evidence: str,
) -> int:
    cur = con.execute(
        """
        INSERT INTO product_matches(run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence, reviewed, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence[:2000], utc_now()),
    )
    con.commit()
    return int(cur.lastrowid)
