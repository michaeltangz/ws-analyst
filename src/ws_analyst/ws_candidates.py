from __future__ import annotations

import csv
import gzip
import json
import re
import sqlite3
import time
import urllib.parse
from functools import lru_cache
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .db import insert_price_observation, upsert_product
from .enrichment import normalize_gtin13
from .matching import dimension_keys, dimension_pair_similarity, format_incompatibility, material_features
from .product_types import core_product_type, same_core_product_type
from .ontology import ontology_category_for_name

GENERIC_TOKENS = {
    'the', 'and', 'with', 'for', 'pack', 'each', 'box', 'black', 'white', 'clear', 'colour', 'color',
    'warehouse', 'stationery', 'officemax', 'new', 'zealand', 'nz', 'of', 'size',
}


@lru_cache(maxsize=20000)
def tokenize(text: str) -> set[str]:
    tokens = set(re.findall(r'[a-z0-9]+', text.lower()))
    return {t for t in tokens if len(t) > 1 and t not in GENERIC_TOKENS}


def fetch_text(url: str, user_agent: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': user_agent})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        data = response.read(20_000_000)
    if url.endswith('.gz') or data[:2] == b'\x1f\x8b':
        data = gzip.decompress(data)
    return data.decode('utf-8', 'replace')


def xml_locations(text: str) -> tuple[str, list[str]]:
    try:
        root = ET.fromstring(text.encode('utf-8'))
    except Exception:
        return 'invalid', []
    tag = root.tag.rsplit('}', 1)[-1]
    locs = []
    for elem in root.iter():
        if elem.tag.rsplit('}', 1)[-1] == 'loc' and elem.text:
            locs.append(elem.text.strip())
    return tag, locs


def cache_path(cache_dir: Path, url: str) -> Path:
    name = re.sub(r'[^A-Za-z0-9_.-]+', '_', urllib.parse.urlsplit(url).path.strip('/') or 'index')[:160]
    return cache_dir / name


def load_ws_sitemap_urls(
    ws_homepage: str,
    robots_text: str,
    user_agent: str,
    cache_dir: Path,
    min_delay: float,
    max_delay: float,
) -> tuple[list[str], dict[str, Any]]:
    import random

    cache_dir.mkdir(parents=True, exist_ok=True)
    sitemap_urls = [line.split(':', 1)[1].strip() for line in robots_text.splitlines() if line.lower().startswith('sitemap:')]
    meta: dict[str, Any] = {'sitemap_index_urls': sitemap_urls, 'product_sitemaps': [], 'errors': []}
    product_urls: list[str] = []
    fetched = 0

    def polite_get(url: str) -> str:
        nonlocal fetched
        path = cache_path(cache_dir, url)
        if path.exists():
            return path.read_text(encoding='utf-8', errors='replace')
        if fetched:
            time.sleep(random.uniform(min_delay, max_delay))
        text = fetch_text(url, user_agent)
        path.write_text(text, encoding='utf-8')
        fetched += 1
        return text

    for index_url in sitemap_urls[:2]:
        try:
            kind, locs = xml_locations(polite_get(index_url))
        except Exception as e:
            meta['errors'].append(f'sitemap_index:{type(e).__name__}')
            continue
        if kind == 'urlset':
            product_urls.extend(locs)
            meta['product_sitemaps'].append({'url': index_url, 'count': len(locs)})
            continue
        product_sitemaps = [u for u in locs if 'product' in urllib.parse.urlsplit(u).path.lower()]
        for sitemap_url in product_sitemaps:
            try:
                child_kind, child_locs = xml_locations(polite_get(sitemap_url))
                if child_kind == 'urlset':
                    product_urls.extend(child_locs)
                    meta['product_sitemaps'].append({'url': sitemap_url, 'count': len(child_locs)})
            except Exception as e:
                meta['errors'].append(f'product_sitemap:{sitemap_url}:{type(e).__name__}')
    deduped = list(dict.fromkeys(product_urls))
    meta['product_url_count'] = len(deduped)
    meta['fetched_sitemaps'] = fetched
    return deduped, meta


@lru_cache(maxsize=20000)
def slug_tokens(url: str) -> set[str]:
    path = urllib.parse.urlsplit(url).path.strip('/')
    parts = path.split('/') if path else []
    slug_part = parts[-1] if parts else ''
    if len(parts) >= 2 and re.fullmatch(r'W\d+(?:\.html?)?', parts[-1], re.I):
        slug_part = parts[-2]
    slug = re.sub(r'\.html?$', '', slug_part)
    return tokenize(slug.replace('-', ' '))


def candidate_score(product_name: str, url: str) -> float:
    want = tokenize(product_name)
    have = slug_tokens(url)
    if not want or not have:
        return 0.0
    overlap = len(want & have)
    coverage = overlap / len(want)
    precision = overlap / len(have)
    return round((coverage * 0.7) + (precision * 0.3), 4)


def select_ws_candidates(product_name: str, sitemap_urls: list[str], limit: int) -> list[tuple[str, float]]:
    scored = [(url, candidate_score(product_name, url)) for url in sitemap_urls]
    scored = [(url, score) for url, score in scored if score >= 0.25]
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:limit]


@lru_cache(maxsize=20000)
def slug_title(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.strip('/')
    parts = path.split('/') if path else []
    slug_part = parts[-1] if parts else ''
    if len(parts) >= 2 and re.fullmatch(r'W\d+(?:\.html?)?', parts[-1], re.I):
        slug_part = parts[-2]
    slug = re.sub(r'\.html?$', '', slug_part)
    return re.sub(r'\s+', ' ', slug.replace('-', ' ')).strip()


def select_ws_candidates_for_queries(
    product_name: str,
    query_variants: list[str],
    sitemap_urls: list[str],
    limit: int = 8,
) -> list[tuple[str, float]]:
    """Rank cached sitemap URLs using specific-to-broad query variants.

    This is catalogue retrieval only: no URL is fetched. Same-core products receive
    a bonus so broad token overlap cannot push unrelated products into the judge pool.
    """
    core = core_product_type(product_name)
    product_category = ontology_category_for_name(product_name)
    product_dimensions = dimension_keys(product_name)
    scored_rows: list[tuple[str, float]] = []
    for url in sitemap_urls:
        base = max((candidate_score(query, url) for query in query_variants), default=0.0)
        title = slug_title(url)
        score = base
        if core:
            score += 0.25 if same_core_product_type(product_name, title) else -0.20
        candidate_dimensions = dimension_keys(title)
        if product_dimensions and candidate_dimensions:
            if product_dimensions & candidate_dimensions:
                score += 0.25
            else:
                score += (0.30 * dimension_pair_similarity(product_name, title)) - 0.15
        elif product_dimensions and not candidate_dimensions:
            score -= 0.05
        candidate_category = ontology_category_for_name(title)
        if product_category and product_category == candidate_category:
            # Ontology-aware retrieval keeps same-category alternatives in the pool.
            # In particular, whiteboard surface-material differences are reviewable
            # alternatives rather than retrieval-time negative evidence.
            score += 0.12
        product_materials = material_features(product_name)
        candidate_materials = material_features(title)
        if product_materials and candidate_materials:
            if product_materials & candidate_materials:
                score += 0.20
            elif product_category != 'whiteboard' or candidate_category != 'whiteboard':
                score -= 0.20
        if format_incompatibility(product_name, title):
            score -= 0.20
        if score >= 0.25:
            scored_rows.append((url, round(score, 4)))
    scored_rows.sort(key=lambda item: item[1], reverse=True)
    return scored_rows[:limit]


def import_manual_ws_csv(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    csv_path: Path,
) -> dict[str, Any]:
    result: dict[str, Any] = {'path': str(csv_path), 'rows': 0, 'errors': [], 'exists': csv_path.exists()}
    if not csv_path.exists():
        return result
    with csv_path.open(newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        required = {'gtin13', 'name', 'price', 'url'}
        missing = required - set(reader.fieldnames or [])
        if missing:
            result['errors'].append(f'missing_columns:{",".join(sorted(missing))}')
            return result
        for line_number, row in enumerate(reader, start=2):
            try:
                name = (row.get('name') or '').strip()
                url = (row.get('url') or '').strip() or None
                if not name:
                    raise ValueError('missing name')
                try:
                    price = float((row.get('price') or '').replace('$', '').replace(',', '').strip())
                except Exception:
                    price = None
                link_metadata = {
                    'competitor_product_id': (row.get('competitor_product_id') or row.get('officemax_product_id') or '').strip() or None,
                    'competitor_name': (row.get('competitor_name') or row.get('officemax_name') or '').strip() or None,
                }
                item = {
                    'product_url': url,
                    'product_code': None,
                    'name': name,
                    'brand': (row.get('brand') or '').strip() or None,
                    'sku': None,
                    'gtin_raw': (row.get('gtin13') or '').strip() or None,
                    'gtin13': normalize_gtin13(row.get('gtin13')),
                    'mpn': (row.get('mpn') or '').strip() or None,
                    'price': price,
                    'currency': 'NZD',
                    'availability': None,
                    'source': 'manual_csv',
                    'jsonld_json': None,
                    'source_metadata_json': json.dumps(link_metadata, ensure_ascii=False),
                }
                product_id = upsert_product(con, retailer_id, item)
                insert_price_observation(con, run_id, product_id, price, None)
                result['rows'] += 1
            except Exception as e:
                result['errors'].append(f'line_{line_number}:{type(e).__name__}:{str(e)[:120]}')
    return result
