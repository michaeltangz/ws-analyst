from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from .db import utc_now
from .politeness import RateLimiter, RobotsPolicy, fetch_robots, pipeline_user_agent, save_robots_snapshot
from .review_memory import normalize_sku, product_sku

Fetcher = Callable[[str, str, int], tuple[bytes, str | None]]

TARGET_IMAGE_BYTES = 10_000
MAX_IMAGE_BYTES = 5_000_000


def init_product_image_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS product_images (
            id INTEGER PRIMARY KEY,
            retailer_key TEXT NOT NULL,
            sku TEXT NOT NULL,
            image_url TEXT,
            source_product_url TEXT,
            fetched_at TEXT,
            fetch_status TEXT NOT NULL,
            content_type TEXT,
            width INTEGER,
            height INTEGER,
            compressed_path TEXT,
            compressed_bytes INTEGER,
            sha256 TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            run_id INTEGER,
            UNIQUE(retailer_key, sku)
        );
        """
    )
    columns = {row['name'] for row in con.execute('PRAGMA table_info(product_images)')}
    if 'run_id' not in columns:
        con.execute('ALTER TABLE product_images ADD COLUMN run_id INTEGER')
    con.commit()


def _jsonld_nodes(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        nodes = [value]
        for key in ('@graph', 'graph'):
            if isinstance(value.get(key), list):
                nodes.extend(_jsonld_nodes(value[key]))
        return nodes
    if isinstance(value, list):
        out: list[dict[str, Any]] = []
        for item in value:
            out.extend(_jsonld_nodes(item))
        return out
    return []


def jsonld_image_url(jsonld_text: str | None) -> str | None:
    if not jsonld_text:
        return None
    try:
        parsed = json.loads(jsonld_text)
    except Exception:
        return None
    for node in _jsonld_nodes(parsed):
        image = node.get('image')
        if isinstance(image, str) and image.startswith('https://'):
            return image
        if isinstance(image, dict):
            url = image.get('url') or image.get('contentUrl')
            if isinstance(url, str) and url.startswith('https://'):
                return url
        if isinstance(image, list):
            for item in image:
                if isinstance(item, str) and item.startswith('https://'):
                    return item
                if isinstance(item, dict):
                    url = item.get('url') or item.get('contentUrl')
                    if isinstance(url, str) and url.startswith('https://'):
                        return url
    return None


def jsonld_description(jsonld_text: str | None) -> str:
    if not jsonld_text:
        return ''
    try:
        parsed = json.loads(jsonld_text)
    except Exception:
        return ''
    for node in _jsonld_nodes(parsed):
        description = node.get('description')
        if isinstance(description, str) and description.strip():
            text = re.sub(r'<[^>]+>', ' ', description)
            return re.sub(r'\s+', ' ', text).strip()
    return ''


def compress_image_bytes(data: bytes, target_bytes: int = TARGET_IMAGE_BYTES) -> tuple[bytes, int, int]:
    """Resize/compress a raster product image toward about 10 KB as deterministic JPEG."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError('image too large')
    Image.MAX_IMAGE_PIXELS = 20_000_000
    with Image.open(io.BytesIO(data)) as opened:
        image = opened.convert('RGB')
    best: tuple[bytes, int, int] | None = None
    for longest in (224, 192, 160, 128, 96, 64):
        resized = image.copy()
        resized.thumbnail((longest, longest), Image.Resampling.LANCZOS)
        for quality in (72, 62, 52, 42, 32, 24):
            buffer = io.BytesIO()
            resized.save(buffer, format='JPEG', quality=quality, optimize=True, progressive=False)
            payload = buffer.getvalue()
            candidate = (payload, resized.width, resized.height)
            if best is None or len(payload) < len(best[0]):
                best = candidate
            if len(payload) <= target_bytes:
                return candidate
    assert best is not None
    return best


def default_fetcher(url: str, user_agent: str, timeout: int) -> tuple[bytes, str | None]:
    request = urllib.request.Request(url, headers={'User-Agent': user_agent, 'Accept': 'image/avif,image/webp,image/jpeg,image/png;q=0.8,*/*;q=0.5'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        data = response.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError('image too large')
    if content_type and not content_type.startswith('image/'):
        raise ValueError('response is not an image: ' + content_type)
    if content_type == 'image/svg+xml':
        raise ValueError('SVG product images are not embedded')
    return data, content_type or None


def cached_image(con: sqlite3.Connection, retailer_key: str, sku: str) -> sqlite3.Row | None:
    return con.execute(
        'SELECT * FROM product_images WHERE retailer_key=? AND sku=?',
        (retailer_key, normalize_sku(sku)),
    ).fetchone()


def record_image_failure(
    con: sqlite3.Connection,
    retailer_key: str,
    sku: str,
    image_url: str | None,
    source_product_url: str | None,
    status: str,
    error: str,
    run_id: int | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO product_images(retailer_key, sku, image_url, source_product_url, fetched_at, fetch_status, error, created_at, run_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(retailer_key, sku) DO NOTHING
        """,
        (retailer_key, normalize_sku(sku), image_url, source_product_url, utc_now(), status, error[:1000], utc_now(), run_id),
    )
    con.commit()


def record_image_success(
    con: sqlite3.Connection,
    data_dir: Path,
    retailer_key: str,
    sku: str,
    image_url: str,
    source_product_url: str | None,
    data: bytes,
    content_type: str | None,
    run_id: int | None = None,
) -> sqlite3.Row:
    compressed, width, height = compress_image_bytes(data)
    key = normalize_sku(sku)
    directory = Path(data_dir) / 'image_cache' / retailer_key
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(compressed).hexdigest()
    path = directory / f'{key}.jpg'
    path.write_bytes(compressed)
    con.execute(
        """
        INSERT INTO product_images(
            retailer_key, sku, image_url, source_product_url, fetched_at, fetch_status, content_type,
            width, height, compressed_path, compressed_bytes, sha256, created_at, run_id
        ) VALUES (?, ?, ?, ?, ?, 'fetched', ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(retailer_key, sku) DO NOTHING
        """,
        (
            retailer_key, key, image_url, source_product_url, utc_now(), content_type,
            width, height, str(path), len(compressed), digest, utc_now(), run_id,
        ),
    )
    con.commit()
    row = cached_image(con, retailer_key, key)
    assert row is not None
    return row


def image_reference_for_product(row: sqlite3.Row | None, retailer_key: str) -> dict[str, Any] | None:
    if row is None:
        return None
    sku = product_sku(row)
    if not sku:
        return None
    return {
        'retailer_key': retailer_key,
        'sku': sku,
        'product_url': row['product_url'],
        'image_url': jsonld_image_url(row['jsonld_json']),
        'name': row['name'],
        'jsonld_json': row['jsonld_json'],
    }


def product_row_for_url(con: sqlite3.Connection, url: str | None) -> sqlite3.Row | None:
    if not url:
        return None
    return con.execute(
        """
        SELECT * FROM products WHERE lower(product_url)=lower(?)
        ORDER BY CASE source WHEN 'manual_csv' THEN 0 WHEN 'jsonld' THEN 1 ELSE 2 END, jsonld_json IS NOT NULL DESC, id DESC
        LIMIT 1
        """,
        (url,),
    ).fetchone()


def compared_pair_product_rows(con: sqlite3.Connection, analysis: dict[str, Any]) -> list[dict[str, Any]]:
    pairs: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str | None]] = set()
    for status, rows in (('accepted', analysis.get('price_gaps', [])), ('needs_checking', analysis.get('needs_checking', []))):
        for item in rows:
            evidence = item.get('evidence') or {}
            comp_url = evidence.get('competitor_url')
            ws_url = evidence.get('ws_url')
            key = (comp_url, ws_url)
            if key in seen:
                continue
            seen.add(key)
            comp_row = product_row_for_url(con, comp_url)
            ws_row = product_row_for_url(con, ws_url)
            pairs.append({
                'status': status,
                'item': item,
                'competitor_row': comp_row,
                'ws_row': ws_row,
                'competitor_image': image_reference_for_product(comp_row, 'officemax'),
                'ws_image': image_reference_for_product(ws_row, 'warehousestationery'),
            })
    return pairs


def expected_image_hosts(retailer_key: str) -> set[str]:
    if retailer_key == 'officemax':
        return {'www.officemax.co.nz', 'officemax.co.nz'}
    if retailer_key == 'warehousestationery':
        return {'www.warehousestationery.co.nz', 'warehousestationery.co.nz'}
    return set()


def image_url_allowed_host(retailer_key: str, url: str) -> bool:
    host = urllib.parse.urlsplit(url).netloc.lower()
    expected = expected_image_hosts(retailer_key)
    return not expected or host in expected


def robots_policy_from_snapshot(data_dir: Path, retailer_key: str, run_id: int) -> RobotsPolicy | None:
    directory = Path(data_dir) / 'robots_snapshots' / retailer_key
    matches = sorted(directory.glob(f'*_run_{run_id}.robots.txt')) if directory.exists() else []
    if not matches:
        return None
    path = matches[-1]
    text = path.read_text(encoding='utf-8', errors='replace')
    robots_url = 'https://www.' + ('officemax.co.nz' if retailer_key == 'officemax' else 'warehousestationery.co.nz') + '/robots.txt'
    parser = urllib.robotparser.RobotFileParser(robots_url)
    parser.parse(text.splitlines())
    delay = parser.crawl_delay('*')
    return RobotsPolicy(robots_url, True, False, float(delay) if delay is not None else None, None, parser, text)


def warm_compared_pair_image_cache(
    con: sqlite3.Connection,
    run_id: int,
    analysis: dict[str, Any],
    data_dir: Path,
    config: dict[str, Any],
    fetcher: Fetcher | None = None,
    sleep: bool = True,
) -> dict[str, Any]:
    """Fetch uncached images for compared pairs once, with per-host polite pacing.

    Existing cache rows — including cached failures — are never re-requested. Products
    without saved JSON-LD image URLs are left as report placeholders rather than causing
    extra product-page hydration.
    """
    init_product_image_schema(con)
    fetcher = fetcher or default_fetcher
    pairs = compared_pair_product_rows(con, analysis)
    refs: dict[tuple[str, str], dict[str, Any]] = {}
    for pair in pairs:
        for key in ('competitor_image', 'ws_image'):
            ref = pair.get(key)
            if ref and ref.get('image_url'):
                refs[(ref['retailer_key'], ref['sku'])] = ref
    summary: dict[str, Any] = {
        'eligible_unique_skus': len(refs), 'already_cached': 0, 'requested': 0, 'fetched': 0,
        'failed': 0, 'robots_disallowed': 0, 'missing_image_url_pairs': 0, 'errors': [],
    }
    for pair in pairs:
        for key in ('competitor_image', 'ws_image'):
            ref = pair.get(key)
            if ref is None or not ref.get('image_url'):
                summary['missing_image_url_pairs'] += 1

    missing = [ref for ref in refs.values() if cached_image(con, ref['retailer_key'], ref['sku']) is None]
    summary['already_cached'] = len(refs) - len(missing)
    if not missing:
        return summary

    polite = config.get('politeness', {})
    user_agent = pipeline_user_agent(config)
    timeout = int(polite.get('request_timeout_seconds', 30))
    limiter = RateLimiter(float(polite.get('min_delay_seconds', 3.0)), float(polite.get('max_delay_seconds', 5.0)))
    policies: dict[str, Any] = {}
    websites = {
        'officemax': 'https://www.officemax.co.nz/',
        'warehousestationery': 'https://www.warehousestationery.co.nz/',
    }
    for retailer_key in {ref['retailer_key'] for ref in missing}:
        policy = robots_policy_from_snapshot(data_dir, retailer_key, run_id)
        if policy is None:
            policy = fetch_robots(websites.get(retailer_key, ''), timeout=timeout, user_agent=user_agent)
            save_robots_snapshot(policy, data_dir, retailer_key, run_id)
        policies[retailer_key] = policy
        if policy.error:
            for ref in [x for x in missing if x['retailer_key'] == retailer_key]:
                record_image_failure(con, retailer_key, ref['sku'], ref['image_url'], ref['product_url'], 'robots_error', policy.error, run_id)
                summary['failed'] += 1
            summary['errors'].append({'retailer': retailer_key, 'error': 'robots_error:' + str(policy.error)})

    for ref in missing:
        retailer_key, sku = ref['retailer_key'], ref['sku']
        if cached_image(con, retailer_key, sku) is not None:
            continue
        url = ref['image_url']
        policy = policies.get(retailer_key)
        if policy is None or policy.error:
            continue
        if not image_url_allowed_host(retailer_key, url):
            record_image_failure(con, retailer_key, sku, url, ref['product_url'], 'unexpected_host', url, run_id)
            summary['failed'] += 1
            continue
        if not policy.allowed(url):
            record_image_failure(con, retailer_key, sku, url, ref['product_url'], 'robots_disallowed', 'disallowed by robots.txt', run_id)
            summary['robots_disallowed'] += 1
            continue
        if sleep:
            limiter.wait(url, policy.crawl_delay)
        summary['requested'] += 1
        try:
            data, content_type = fetcher(url, user_agent, timeout)
            record_image_success(con, data_dir, retailer_key, sku, url, ref['product_url'], data, content_type, run_id)
            summary['fetched'] += 1
        except Exception as exc:
            record_image_failure(con, retailer_key, sku, url, ref['product_url'], 'fetch_failed', f'{type(exc).__name__}: {exc}', run_id)
            summary['failed'] += 1
            summary['errors'].append({'retailer': retailer_key, 'sku': sku, 'error': f'{type(exc).__name__}: {exc}'})
    return summary
