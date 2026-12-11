from __future__ import annotations

import json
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

        CREATE TABLE IF NOT EXISTS agent_steps (
            id INTEGER PRIMARY KEY,
            run_id INTEGER REFERENCES runs(id),
            agent TEXT NOT NULL,
            step_key TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            status TEXT NOT NULL,
            input_ref TEXT,
            output_ref TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            reasoning_tokens INTEGER,
            cost_usd REAL,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            error_class TEXT
        );
        """
    )
    con.commit()
    init_milestone3_schema(con)
    init_search_schema(con)
    from .review_memory import init_review_schema, seed_match_reviews
    init_review_schema(con)
    seed_match_reviews(con)
    from .product_images import init_product_image_schema
    init_product_image_schema(con)
    init_ontology_schema(con)
    from .ontology import seed_ontology_v0
    seed_ontology_v0(con)


def init_ontology_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS ontology_versions (
            id INTEGER PRIMARY KEY,
            version TEXT NOT NULL UNIQUE,
            parent_version TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            approved_by TEXT,
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS ontology_categories (
            id INTEGER PRIMARY KEY,
            version_id INTEGER NOT NULL REFERENCES ontology_versions(id),
            parent_id INTEGER,
            name TEXT NOT NULL,
            path TEXT NOT NULL,
            status TEXT NOT NULL,
            UNIQUE(version_id, path)
        );

        CREATE TABLE IF NOT EXISTS ontology_attributes (
            id INTEGER PRIMARY KEY,
            version_id INTEGER NOT NULL REFERENCES ontology_versions(id),
            category_id INTEGER NOT NULL REFERENCES ontology_categories(id),
            name TEXT NOT NULL,
            allowed_values_json TEXT NOT NULL,
            comparison_rule TEXT NOT NULL,
            status TEXT NOT NULL,
            UNIQUE(version_id, category_id, name)
        );

        CREATE TABLE IF NOT EXISTS product_category_assignments (
            id INTEGER PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id),
            category_id INTEGER NOT NULL REFERENCES ontology_categories(id),
            attributes_json TEXT NOT NULL,
            confidence REAL NOT NULL,
            source TEXT NOT NULL,
            evidence TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ontology_change_proposals (
            id INTEGER PRIMARY KEY,
            parent_version_id INTEGER NOT NULL REFERENCES ontology_versions(id),
            proposal_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            source_signal TEXT NOT NULL,
            status TEXT NOT NULL,
            llm_model TEXT,
            llm_cost REAL,
            reviewer TEXT,
            created_at TEXT NOT NULL,
            reviewed_at TEXT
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
        INSERT INTO llm_calls(run_id, purpose, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, reasoning_tokens, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            usage.get('reasoning'),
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
            source TEXT NOT NULL CHECK(source IN ('jsonld', 'manual_csv', 'search')),
            jsonld_json TEXT,
            evidence_text TEXT,
            source_date TEXT,
            source_metadata_json TEXT,
            brand_segment TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            UNIQUE(retailer_id, product_url, source)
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
            promo_label TEXT,
            start_date TEXT,
            end_date TEXT,
            currency TEXT,
            evidence_text TEXT,
            surface TEXT,
            position_index INTEGER,
            screenshot_region_json TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS campaign_pages (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            retailer_id INTEGER NOT NULL REFERENCES retailers(id),
            page_id INTEGER REFERENCES pages_visited(id),
            url TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            final_url TEXT,
            campaign_name TEXT NOT NULL,
            homepage_surface TEXT,
            homepage_position INTEGER,
            campaign_order INTEGER,
            capture_status TEXT NOT NULL,
            skip_reason TEXT,
            product_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, canonical_url)
        );

        CREATE TABLE IF NOT EXISTS campaign_product_links (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            campaign_page_id INTEGER NOT NULL REFERENCES campaign_pages(id),
            promotion_id INTEGER REFERENCES promotions(id),
            canonical_product_url TEXT NOT NULL,
            product_url TEXT,
            product_code TEXT,
            product_name TEXT NOT NULL,
            position_index INTEGER,
            dedupe_key TEXT NOT NULL,
            compare_status TEXT NOT NULL,
            is_new_unique INTEGER NOT NULL DEFAULT 0,
            seasonal_baseline_excluded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(campaign_page_id, dedupe_key)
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


def _table_sql(con: sqlite3.Connection, name: str) -> str:
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row['sql'] if row else ''


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row['name'] for row in con.execute(f'PRAGMA table_info({table})')}


def _add_column_if_missing(con: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if column not in _columns(con, table):
        con.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')



def _add_promotion_placement_columns(con: sqlite3.Connection) -> None:
    _add_column_if_missing(con, 'promotions', 'surface', 'TEXT')
    _add_column_if_missing(con, 'promotions', 'position_index', 'INTEGER')
    _add_column_if_missing(con, 'promotions', 'screenshot_region_json', 'TEXT')
    con.execute("UPDATE promotions SET surface='promotions_page' WHERE surface IS NULL AND lower(source_page_url) LIKE '%/promotions%'")

def _repair_products_old_foreign_keys(con: sqlite3.Connection) -> None:
    # Repair child tables whose FK target was rewritten during an older products rebuild.
    broken = []
    for table in ('price_observations', 'promotions', 'product_matches'):
        try:
            if any(row['table'] == 'products_old' for row in con.execute(f'PRAGMA foreign_key_list({table})')):
                broken.append(table)
        except sqlite3.Error:
            continue
    if not broken:
        return
    con.execute('PRAGMA foreign_keys=OFF')
    if 'price_observations' in broken:
        con.execute('ALTER TABLE price_observations RENAME TO price_observations_rebuild_old')
        con.execute('''CREATE TABLE price_observations (
            id INTEGER PRIMARY KEY,
            run_id INTEGER REFERENCES runs(id),
            product_id INTEGER NOT NULL REFERENCES products(id),
            price_incl_gst REAL,
            availability TEXT,
            observed_at TEXT NOT NULL
        )''')
        con.execute('''INSERT INTO price_observations(id, run_id, product_id, price_incl_gst, availability, observed_at)
            SELECT id, run_id, product_id, price_incl_gst, availability, observed_at FROM price_observations_rebuild_old''')
        con.execute('DROP TABLE price_observations_rebuild_old')
    if 'promotions' in broken:
        con.execute('ALTER TABLE promotions RENAME TO promotions_rebuild_old')
        con.execute('''CREATE TABLE promotions (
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
            promo_label TEXT,
            start_date TEXT,
            end_date TEXT,
            currency TEXT,
            evidence_text TEXT,
            surface TEXT,
            position_index INTEGER,
            screenshot_region_json TEXT,
            created_at TEXT NOT NULL
        )''')
        old_cols = _columns(con, 'promotions_rebuild_old')
        promo_cols = [
            'id', 'run_id', 'retailer_id', 'page_id', 'source_page_url', 'product_id', 'product_name', 'brand', 'barcode', 'product_url',
            'regular_price', 'sale_price', 'discount_text', 'discount_percent', 'promo_text', 'promo_label', 'start_date', 'end_date', 'currency', 'evidence_text', 'created_at'
        ]
        select_cols = [column if column in old_cols else f'NULL AS {column}' for column in promo_cols]
        con.execute(f"INSERT INTO promotions({', '.join(promo_cols)}) SELECT {', '.join(select_cols)} FROM promotions_rebuild_old")
        con.execute('DROP TABLE promotions_rebuild_old')
    if 'product_matches' in broken:
        con.execute('ALTER TABLE product_matches RENAME TO product_matches_rebuild_old')
        con.execute('''CREATE TABLE product_matches (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            competitor_product_id INTEGER NOT NULL REFERENCES products(id),
            ws_product_id INTEGER REFERENCES products(id),
            method TEXT NOT NULL CHECK(method IN ('barcode', 'mpn', 'name')),
            confidence REAL NOT NULL,
            status TEXT NOT NULL,
            evidence TEXT,
            reviewed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            match_type TEXT,
            price_source TEXT,
            competitor_price_incl_gst REAL,
            ws_price_incl_gst REAL,
            price_confidence REAL,
            shelf_price_delta REAL,
            competitor_unit_price REAL,
            ws_unit_price REAL,
            unit_type TEXT,
            unit_price_delta REAL,
            brand_segment TEXT
        )''')
        con.execute('''INSERT INTO product_matches(
            id, run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence, reviewed, created_at,
            match_type, price_source, competitor_price_incl_gst, ws_price_incl_gst, price_confidence,
            shelf_price_delta, competitor_unit_price, ws_unit_price, unit_type, unit_price_delta, brand_segment
        ) SELECT id, run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence, reviewed, created_at,
            match_type, price_source, competitor_price_incl_gst, ws_price_incl_gst, price_confidence,
            shelf_price_delta, competitor_unit_price, ws_unit_price, unit_type, unit_price_delta, brand_segment
        FROM product_matches_rebuild_old''')
        con.execute('DROP TABLE product_matches_rebuild_old')
    con.execute('PRAGMA foreign_keys=ON')
    con.commit()


def init_search_schema(con: sqlite3.Connection) -> None:
    """Additive/migrating schema for Tavily search-based WS candidates."""
    product_sql = _table_sql(con, 'products')
    needs_rebuild = bool(product_sql) and (
        "'search'" not in product_sql or 'UNIQUE(retailer_id, product_url)' in product_sql.replace('\n', ' ')
    )
    if needs_rebuild:
        con.execute('PRAGMA foreign_keys=OFF')
        con.execute('PRAGMA legacy_alter_table=ON')
        con.execute('ALTER TABLE products RENAME TO products_old')
        con.execute(
            """
            CREATE TABLE products (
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
                source TEXT NOT NULL CHECK(source IN ('jsonld', 'manual_csv', 'search')),
                jsonld_json TEXT,
                evidence_text TEXT,
                source_date TEXT,
                source_metadata_json TEXT,
                brand_segment TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                UNIQUE(retailer_id, product_url, source)
            )
            """
        )
        old_cols = _columns(con, 'products_old')
        base_cols = [
            'id','retailer_id','product_url','product_code','name','brand','sku','gtin_raw','gtin13','mpn',
            'price','currency','availability','source','jsonld_json','first_seen_at','last_seen_at'
        ]
        select_cols = [c if c in old_cols else f'NULL AS {c}' for c in base_cols]
        con.execute(
            f"INSERT INTO products({', '.join(base_cols)}) SELECT {', '.join(select_cols)} FROM products_old"
        )
        con.execute('DROP TABLE products_old')
        con.execute('PRAGMA legacy_alter_table=OFF')
        con.execute('PRAGMA foreign_keys=ON')
    else:
        con.execute(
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
                source TEXT NOT NULL CHECK(source IN ('jsonld', 'manual_csv', 'search')),
                jsonld_json TEXT,
                evidence_text TEXT,
                source_date TEXT,
                source_metadata_json TEXT,
                brand_segment TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                UNIQUE(retailer_id, product_url, source)
            )
            """
        )
    for column, definition in [
        ('evidence_text', 'TEXT'),
        ('source_date', 'TEXT'),
        ('source_metadata_json', 'TEXT'),
        ('brand_segment', 'TEXT'),
    ]:
        _add_column_if_missing(con, 'products', column, definition)

    for column, definition in [
        ('match_type', 'TEXT'),
        ('price_source', 'TEXT'),
        ('competitor_price_incl_gst', 'REAL'),
        ('ws_price_incl_gst', 'REAL'),
        ('price_confidence', 'REAL'),
        ('shelf_price_delta', 'REAL'),
        ('competitor_unit_price', 'REAL'),
        ('ws_unit_price', 'REAL'),
        ('unit_type', 'TEXT'),
        ('unit_price_delta', 'REAL'),
        ('brand_segment', 'TEXT'),
        ('rule_ws_product_id', 'INTEGER'),
        ('rule_confidence', 'REAL'),
        ('rule_status', 'TEXT'),
        ('llm_is_equivalent', 'INTEGER'),
        ('llm_product_type', 'TEXT'),
        ('llm_key_differences_json', 'TEXT'),
        ('llm_reason', 'TEXT'),
        ('llm_response_path', 'TEXT'),
        ('shelf_price_pct_delta', 'REAL'),
        ('llm_guardrail_applied', 'INTEGER'),
        ('llm_guardrail_reason', 'TEXT'),
        ('ontology_category', 'TEXT'),
        ('ontology_status', 'TEXT'),
        ('ontology_reasons_json', 'TEXT'),
        ('ontology_notes_json', 'TEXT'),
        ('ontology_attributes_json', 'TEXT'),
        ('ontology_material_alternative', 'INTEGER'),
    ]:
        _add_column_if_missing(con, 'product_matches', column, definition)
    _add_column_if_missing(con, 'promotions', 'promo_label', 'TEXT')
    _add_promotion_placement_columns(con)
    _add_column_if_missing(con, 'llm_calls', 'reasoning_tokens', 'INTEGER')
    _add_column_if_missing(con, 'campaign_product_links', 'seasonal_baseline_excluded', 'INTEGER NOT NULL DEFAULT 0')

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS search_queries (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            competitor_product_id INTEGER NOT NULL REFERENCES products(id),
            query TEXT NOT NULL,
            query_number INTEGER NOT NULL,
            credits_reported REAL,
            credits_estimated REAL,
            results_count INTEGER,
            product_results_count INTEGER,
            response_path TEXT,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    _repair_products_old_foreign_keys(con)
    _add_promotion_placement_columns(con)
    con.commit()


def insert_agent_step(
    con: sqlite3.Connection,
    run_id: int,
    agent: str,
    step_key: str,
    attempt: int,
    status: str,
    input_ref: str | None,
    output_ref: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    reasoning_tokens: int | None,
    cost_usd: float | None,
    started_at: str,
    finished_at: str,
    error_class: str | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO agent_steps(
            run_id, agent, step_key, attempt, status, input_ref, output_ref,
            input_tokens, output_tokens, reasoning_tokens, cost_usd, started_at, finished_at, error_class
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, agent, step_key, attempt, status, input_ref, output_ref, input_tokens, output_tokens, reasoning_tokens, cost_usd, started_at, finished_at, error_class),
    )
    con.commit()
    return int(cur.lastrowid)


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
            regular_price, sale_price, discount_text, discount_percent, promo_text, promo_label, start_date, end_date,
            currency, evidence_text, surface, position_index, screenshot_region_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            item.get('promo_label'),
            item.get('start_date'),
            item.get('end_date'),
            item.get('currency'),
            item.get('evidence_text'),
            item.get('surface'),
            item.get('position_index'),
            json.dumps(item.get('screenshot_region'), ensure_ascii=False) if item.get('screenshot_region') else None,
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
    source = item.get('source') or 'jsonld'
    existing = None
    if product_url:
        existing = con.execute(
            'SELECT id, first_seen_at FROM products WHERE retailer_id=? AND product_url=? AND source=?',
            (retailer_id, product_url, source),
        ).fetchone()
    if existing is None and item.get('gtin13'):
        existing = con.execute(
            'SELECT id, first_seen_at FROM products WHERE retailer_id=? AND gtin13=? AND source=? AND product_url IS NULL',
            (retailer_id, item.get('gtin13'), source),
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
        source,
        item.get('jsonld_json'),
        item.get('evidence_text'),
        item.get('source_date'),
        item.get('source_metadata_json'),
        item.get('brand_segment'),
        now,
    )
    if existing:
        product_id = int(existing['id'] if isinstance(existing, sqlite3.Row) else existing[0])
        con.execute(
            """
            UPDATE products SET product_url=?, product_code=?, name=?, brand=?, sku=?, gtin_raw=?, gtin13=?, mpn=?,
                price=?, currency=?, availability=?, source=?, jsonld_json=?, evidence_text=?, source_date=?,
                source_metadata_json=?, brand_segment=?, last_seen_at=?
            WHERE id=?
            """,
            values[1:] + (product_id,),
        )
    else:
        cur = con.execute(
            """
            INSERT INTO products(retailer_id, product_url, product_code, name, brand, sku, gtin_raw, gtin13, mpn,
                price, currency, availability, source, jsonld_json, evidence_text, source_date, source_metadata_json,
                brand_segment, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    details: dict[str, Any] | None = None,
) -> int:
    details = details or {}
    cur = con.execute(
        """
        INSERT INTO product_matches(
            run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence, reviewed, created_at,
            match_type, price_source, competitor_price_incl_gst, ws_price_incl_gst, price_confidence,
            shelf_price_delta, competitor_unit_price, ws_unit_price, unit_type, unit_price_delta, brand_segment,
            rule_ws_product_id, rule_confidence, rule_status, llm_is_equivalent, llm_product_type,
            llm_key_differences_json, llm_reason, llm_response_path, shelf_price_pct_delta,
            llm_guardrail_applied, llm_guardrail_reason,
            ontology_category, ontology_status, ontology_reasons_json, ontology_notes_json,
            ontology_attributes_json, ontology_material_alternative
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, competitor_product_id, ws_product_id, method, confidence, status, evidence[:2000], utc_now(),
            details.get('match_type'), details.get('price_source'), details.get('competitor_price_incl_gst'),
            details.get('ws_price_incl_gst'), details.get('price_confidence'), details.get('shelf_price_delta'),
            details.get('competitor_unit_price'), details.get('ws_unit_price'), details.get('unit_type'),
            details.get('unit_price_delta'), details.get('brand_segment'),
            details.get('rule_ws_product_id'), details.get('rule_confidence'), details.get('rule_status'),
            details.get('llm_is_equivalent'), details.get('llm_product_type'), details.get('llm_key_differences_json'),
            details.get('llm_reason'), details.get('llm_response_path'), details.get('shelf_price_pct_delta'),
            details.get('llm_guardrail_applied'), details.get('llm_guardrail_reason'),
            details.get('ontology_category'), details.get('ontology_status'),
            json.dumps(details.get('ontology_reasons') or [], ensure_ascii=False),
            json.dumps(details.get('ontology_notes') or [], ensure_ascii=False),
            json.dumps({
                'competitor': details.get('ontology_competitor_attributes') or {},
                'candidate': details.get('ontology_candidate_attributes') or {},
                'unknowns': details.get('ontology_unknowns') or [],
            }, ensure_ascii=False, sort_keys=True),
            details.get('ontology_material_alternative'),
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def insert_campaign_page(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    page_id: int | None,
    target: dict[str, Any],
    final_url: str | None,
    capture_status: str,
    skip_reason: str | None,
    product_count: int,
) -> int:
    canonical_url = target.get('canonical_url') or target.get('url') or ''
    cur = con.execute(
        """
        INSERT INTO campaign_pages(
            run_id, retailer_id, page_id, url, canonical_url, final_url, campaign_name,
            homepage_surface, homepage_position, campaign_order, capture_status, skip_reason,
            product_count, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, canonical_url) DO UPDATE SET
            page_id=excluded.page_id,
            final_url=excluded.final_url,
            campaign_name=excluded.campaign_name,
            homepage_surface=excluded.homepage_surface,
            homepage_position=excluded.homepage_position,
            campaign_order=excluded.campaign_order,
            capture_status=excluded.capture_status,
            skip_reason=excluded.skip_reason,
            product_count=excluded.product_count
        """,
        (
            run_id,
            retailer_id,
            page_id,
            target.get('url') or canonical_url,
            canonical_url,
            final_url,
            (target.get('campaign_name') or target.get('url') or 'campaign')[:500],
            target.get('homepage_surface'),
            target.get('homepage_position'),
            target.get('campaign_order'),
            capture_status,
            skip_reason,
            int(product_count or 0),
            utc_now(),
        ),
    )
    con.commit()
    row = con.execute(
        'SELECT id FROM campaign_pages WHERE run_id=? AND canonical_url=?',
        (run_id, canonical_url),
    ).fetchone()
    return int(row['id'])


def insert_campaign_product_link(
    con: sqlite3.Connection,
    run_id: int,
    campaign_page_id: int,
    promotion_id: int | None,
    item: dict[str, Any],
) -> int:
    canonical_url = item.get('canonical_product_url') or item.get('product_url') or ''
    cur = con.execute(
        """
        INSERT INTO campaign_product_links(
            run_id, campaign_page_id, promotion_id, canonical_product_url, product_url,
            product_code, product_name, position_index, dedupe_key, compare_status,
            is_new_unique, seasonal_baseline_excluded, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(campaign_page_id, dedupe_key) DO UPDATE SET
            promotion_id=excluded.promotion_id,
            product_url=excluded.product_url,
            product_code=excluded.product_code,
            product_name=excluded.product_name,
            position_index=excluded.position_index,
            dedupe_key=excluded.dedupe_key,
            compare_status=excluded.compare_status,
            is_new_unique=excluded.is_new_unique,
            seasonal_baseline_excluded=excluded.seasonal_baseline_excluded
        """,
        (
            run_id,
            campaign_page_id,
            promotion_id,
            canonical_url,
            item.get('product_url'),
            item.get('product_code') or item.get('sku'),
            item.get('product_name') or '',
            item.get('position_index'),
            item.get('dedupe_key') or canonical_url,
            item.get('compare_status') or 'captured_not_compared',
            int(item.get('is_new_unique') or 0),
            int(item.get('seasonal_baseline_excluded') or 0),
            utc_now(),
        ),
    )
    con.commit()
    row = con.execute(
        'SELECT id FROM campaign_product_links WHERE campaign_page_id=? AND dedupe_key=?',
        (campaign_page_id, item.get('dedupe_key') or canonical_url),
    ).fetchone()
    return int(row['id'])
