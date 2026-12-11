from __future__ import annotations

import re
import sqlite3
from typing import Any

from .db import utc_now


def normalize_sku(value: str | None) -> str:
    return re.sub(r'\s+', '', (value or '').upper())


def sku_from_product_url(url: str | None) -> str:
    text = url or ''
    ws = re.search(r'/(W\d+)\.html(?:[?#].*)?$', text, re.I)
    if ws:
        return ws.group(1).upper()
    om = re.search(r'-(\d+)(?:[?#].*)?$', text)
    return om.group(1) if om else ''


def product_sku(row: sqlite3.Row | dict[str, Any]) -> str:
    def get(key: str) -> Any:
        return row[key] if key in row.keys() else None  # type: ignore[attr-defined]
    try:
        return normalize_sku(row['sku'] or row['product_code'] or sku_from_product_url(row['product_url']))  # type: ignore[index]
    except (TypeError, KeyError, IndexError):
        return normalize_sku(row.get('sku') or row.get('product_code') or sku_from_product_url(row.get('product_url')))  # type: ignore[union-attr]


def init_review_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS match_reviews (
            id INTEGER PRIMARY KEY,
            competitor_retailer_key TEXT NOT NULL,
            competitor_sku TEXT NOT NULL,
            ws_sku TEXT NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected')),
            reviewer TEXT NOT NULL,
            review_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            competitor_product_name TEXT,
            ws_product_name TEXT,
            competitor_product_url TEXT,
            ws_product_url TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_match_reviews_competitor
            ON match_reviews(competitor_retailer_key, competitor_sku, id);
        CREATE INDEX IF NOT EXISTS idx_match_reviews_pair
            ON match_reviews(competitor_retailer_key, competitor_sku, ws_sku, id);
        """
    )
    con.commit()


def insert_match_review(
    con: sqlite3.Connection,
    competitor_retailer_key: str,
    competitor_sku: str,
    ws_sku: str,
    decision: str,
    reviewer: str,
    review_date: str,
    reason: str,
    competitor_product_name: str | None = None,
    ws_product_name: str | None = None,
    competitor_product_url: str | None = None,
    ws_product_url: str | None = None,
) -> int:
    if decision not in {'accepted', 'rejected'}:
        raise ValueError('decision must be accepted or rejected')
    cur = con.execute(
        """
        INSERT INTO match_reviews(
            competitor_retailer_key, competitor_sku, ws_sku, decision, reviewer, review_date, reason,
            competitor_product_name, ws_product_name, competitor_product_url, ws_product_url, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            competitor_retailer_key,
            normalize_sku(competitor_sku),
            normalize_sku(ws_sku),
            decision,
            reviewer,
            review_date,
            reason,
            competitor_product_name,
            ws_product_name,
            competitor_product_url,
            ws_product_url,
            utc_now(),
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def seed_match_reviews(con: sqlite3.Connection) -> None:
    """Seed the business-approved MT14 wall-planner pair once.

    The row is deliberately a review-memory fact, not a matcher threshold or confidence
    change. The date is the date the business feedback was supplied.
    """
    key = ('officemax', '2548674', 'W3068189', 'accepted', 'business reviewer', '2026-12-11')
    exists = con.execute(
        """
        SELECT 1 FROM match_reviews
        WHERE competitor_retailer_key=? AND competitor_sku=? AND ws_sku=? AND decision=? AND reviewer=? AND review_date=?
        LIMIT 1
        """,
        key,
    ).fetchone()
    if exists:
        return
    insert_match_review(
        con,
        'officemax',
        '2548674',
        'W3068189',
        'accepted',
        'business reviewer',
        '2026-12-11',
        'MT14: basically the same competing product',
        'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027',
        'WS 2027 Wall Planner 1000x700mm',
        'https://www.officemax.co.nz/Office-Products/Diaries-Calendars-Planners/Planners/OfficeMax-Dated-Year-Planner-Double-Sided-Laminated-990x700mm-2027-2548674',
        'https://www.warehousestationery.co.nz/p/ws-2027-wall-planner-1000x700mm/W3068189.html',
    )


def latest_review_decisions(
    con: sqlite3.Connection,
    competitor_retailer_key: str,
    competitor_sku: str,
) -> dict[str, sqlite3.Row]:
    """Return the latest decision row for each WS SKU for one competitor product."""
    rows = con.execute(
        """
        SELECT * FROM match_reviews
        WHERE competitor_retailer_key=? AND competitor_sku=?
        ORDER BY id
        """,
        (competitor_retailer_key, normalize_sku(competitor_sku)),
    ).fetchall()
    latest: dict[str, sqlite3.Row] = {}
    for row in rows:
        latest[normalize_sku(row['ws_sku'])] = row
    return latest
