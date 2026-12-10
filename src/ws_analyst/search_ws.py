from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .brands import brand_segment, is_house_brand, norm_brand
from .product_types import core_product_type, reorder_core_product_tokens
from .db import insert_price_observation, upsert_product, utc_now

TAVILY_SEARCH_URL = 'https://api.tavily.com/search'
STOP_TOKENS = {
    'the', 'and', 'for', 'with', 'new', 'zealand', 'nz', 'of', 'a', 'an', 'in', 'on', 'by',
    'officemax', 'warehouse', 'stationery', 'ws', 'size', 'pack', 'box', 'carton', 'piece', 'pieces', 'pages', 'sheets',
}
MEASUREMENT_RE = re.compile(
    r'\b\d+(?:\.\d+)?\s?x\s?\d+(?:\.\d+)?\s?mm\b|\b\d+(?:\.\d+)?\s?(?:mm|cm|ml|l|g|kg|m)\b',
    re.I,
)
PACK_RE = re.compile(
    r'\b(?:carton|box|pack|pkt)\s+of\s+\d+\b|\b\d+\s?(?:pack|pcs|pieces|piece|pages|sheets)\b',
    re.I,
)
PRICE_RE = re.compile(r'(?:NZ\$|\$)\s?(\d{1,5}(?:,\d{3})*(?:\.\d{2})?)', re.I)


def _clean_query_token(token: str) -> str:
    return token.lower().strip('.,/\\()[]{}')


def split_product_terms(name: str, brand: str | None = None) -> dict[str, list[str]]:
    if brand:
        brand_pattern = re.escape(brand.strip()).replace(r"\ ", r"\s+")
        name = re.sub(rf"^\s*{brand_pattern}\b\s*", "", name, flags=re.I)
    measurements = [re.sub(r'\s+', '', m.group(0)).lower() for m in MEASUREMENT_RE.finditer(name)]
    packs = [re.sub(r'\s+', ' ', m.group(0)).lower() for m in PACK_RE.finditer(name)]
    without_specs = MEASUREMENT_RE.sub(' ', name)
    without_specs = PACK_RE.sub(' ', without_specs)
    raw_tokens = re.findall(r'[a-z0-9]+', without_specs.lower())
    type_tokens: list[str] = []
    skip_next_qty = False
    for token in raw_tokens:
        token = _clean_query_token(token)
        if not token or token in STOP_TOKENS:
            skip_next_qty = token in {'box', 'carton', 'pack', 'pkt'}
            continue
        if skip_next_qty and token.isdigit():
            skip_next_qty = False
            continue
        skip_next_qty = False
        if len(token) > 1 or token.isdigit():
            type_tokens.append(token)
    # Product type is deliberately compact: leading descriptive/product-noun tokens.
    return {
        'product_type_long': type_tokens[:6],
        'product_type_short': type_tokens[:3],
        'measurements': list(dict.fromkeys(measurements)),
        'packs': list(dict.fromkeys(packs)),
    }


def build_search_queries(name: str, brand: str | None) -> tuple[str, str]:
    terms = split_product_terms(name, brand)
    long_tokens = reorder_core_product_tokens(name, terms['product_type_long'])
    short_tokens = reorder_core_product_tokens(name, terms['product_type_short'])
    type_long = ' '.join(long_tokens)
    type_short = ' '.join(short_tokens)
    measurements = ' '.join(terms['measurements'])
    packs = ' '.join(terms['packs'])
    size_pack = ' '.join(part for part in [measurements, packs] if part)
    real_brand = ''
    if brand and not is_house_brand(brand, name):
        # Keep genuine brands such as 3M/Bic/HP, but omit retailer/house brands.
        real_brand = re.sub(r'\s+', ' ', brand).strip()
    query1 = ' '.join(part for part in [real_brand, type_long, size_pack] if part)
    core = core_product_type(name)
    if core:
        # Query 2 is the deliberately broad same-product-type fallback. Keep
        # the core noun first and use only size/pack constraints; materials such
        # as acrylic/porcelain belong in the specific query after the noun, not
        # as standalone search anchors.
        paper_sizes = list(dict.fromkeys(x.lower() for x in re.findall(r'\ba\d\b', name, flags=re.I)))
        fallback_parts = paper_sizes + terms['measurements']
        if not fallback_parts and terms['packs']:
            fallback_parts = [terms['packs'][0]]
        fallback_spec = ' '.join(fallback_parts)
        query2 = ' '.join(part for part in [core, fallback_spec] if part)
    else:
        query2 = ' '.join(part for part in [type_short or type_long, measurements] if part)
    query1 = re.sub(r'\s+', ' ', query1).strip() or name
    query2 = re.sub(r'\s+', ' ', query2).strip() or query1
    return query1[:180], query2[:180]


def build_product_query_variants(name: str, brand: str | None) -> list[str]:
    """Return specific-to-broad query variants for candidate retrieval."""
    q1, q2 = build_search_queries(name, brand)
    variants = [q1]
    if q2 != q1:
        variants.append(q2)
    core = core_product_type(name)
    if core and core not in variants:
        variants.append(core)
    return list(dict.fromkeys(variants))[:3]


def canonical_product_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.split('?', 1)[0].split('#', 1)[0].rstrip('/')
    parts = urllib.parse.urlsplit(cleaned)
    path = re.sub(
        r'/w(\d+\.html?)$',
        lambda match: '/W' + match.group(1),
        parts.path,
        flags=re.I,
    )
    if parts.scheme and parts.netloc:
        return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, '', ''))
    return path


def canonical_params(query: str) -> dict[str, Any]:
    return {
        'query': query,
        'search_depth': 'basic',
        'topic': 'general',
        'max_results': 5,
        'include_domains': ['warehousestationery.co.nz'],
        'include_domains_mode': 'restrict',
        'include_answer': False,
        'include_raw_content': False,
        'include_usage': True,
    }


def cache_file(cache_dir: Path, query: str) -> Path:
    payload = json.dumps(canonical_params(query), sort_keys=True)
    return cache_dir / f'{hashlib.sha256(payload.encode()).hexdigest()}.json'


def cache_entry_age_seconds(path: Path, data: dict[str, Any] | None = None) -> float | None:
    """Age of a Tavily cache entry, preferring embedded fetch time over file mtime."""
    fetched_at = (data or {}).get('_cache_fetched_at')
    if fetched_at:
        try:
            parsed = datetime.fromisoformat(str(fetched_at))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, time.time() - parsed.timestamp())
        except Exception:
            pass
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def cache_entry_fresh(path: Path, data: dict[str, Any] | None, freshness_seconds: float) -> bool:
    age = cache_entry_age_seconds(path, data)
    return age is not None and age <= freshness_seconds


def tavily_search(
    query: str,
    api_key: str,
    cache_dir: Path,
    use_cache: bool = True,
    timeout: int = 30,
    freshness_seconds: float = 14 * 24 * 60 * 60,
) -> dict[str, Any]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_file(cache_dir, query)
    if use_cache and path.exists():
        data = json.loads(path.read_text(encoding='utf-8'))
        if cache_entry_fresh(path, data, freshness_seconds):
            data['_cache_hit'] = True
            return data
    payload = json.dumps(canonical_params(query)).encode('utf-8')
    req = urllib.request.Request(
        TAVILY_SEARCH_URL,
        data=payload,
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace')[:2000]
        raise RuntimeError(f'Tavily HTTP {e.code}: {body}') from e
    fetched_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    data['_cache_hit'] = False
    data['_cache_fetched_at'] = fetched_at
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    return data


def is_ws_product_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return False
    host = parts.netloc.lower().split(':', 1)[0]
    path = parts.path.lower()
    return (
        (host == 'warehousestationery.co.nz' or host.endswith('.warehousestationery.co.nz'))
        and path.startswith('/p/')
        and path.endswith('.html')
    )


def clean_ws_title(title: str) -> str:
    title = re.sub(r'\s+[|-]\s+Warehouse Stationery.*$', '', title, flags=re.I).strip()
    title = re.sub(r'\s+', ' ', title)
    return title[:300]


def non_price_context(text: str, start: int, end: int) -> bool:
    # Exclude amounts that complete delivery/shipping-threshold phrases, e.g.
    # "free delivery on orders over $85". Do not look far after the amount:
    # a genuine product price may be followed later by the same site-wide message.
    before = text[max(0, start - 55):start].lower()
    return bool(re.search(r'(free\s+delivery|delivery|shipping|orders)\s+(?:on\s+)?(?:orders\s+)?over\s*$', before))


def quantity_signature(text: str | None) -> tuple[float, str] | None:
    """Return a coarse quantity signature used to detect pack-size mismatches."""
    value = (text or '').lower()
    if not value:
        return None
    pack = re.search(r'\b(?:carton|box|pack|pkt)\s+of\s+(\d+(?:\.\d+)?)\b', value)
    if not pack:
        pack = re.search(r'\b(\d+(?:\.\d+)?)\s?(?:pack|pcs|pieces|piece)\b', value)
    pack_count = float(pack.group(1)) if pack else 1.0
    metre_matches = re.findall(r'(?<![a-z0-9])(\d+(?:\.\d+)?)\s?m\b', value)
    if metre_matches:
        return float(metre_matches[-1]) * pack_count, 'metre'
    sheet = re.search(r'\b(\d+(?:\.\d+)?)\s?(sheet|sheets)\b', value)
    if sheet:
        return float(sheet.group(1)) * pack_count, 'sheet'
    page = re.search(r'\b(\d+(?:\.\d+)?)\s?(page|pages)\b', value)
    if page:
        return float(page.group(1)) * pack_count, 'page'
    if pack:
        return pack_count, 'item'
    return None


def has_pack_quantity_suffix(text: str, end: int) -> bool:
    """Whether text immediately after a matched title adds a pack quantity."""
    following = text[end:end + 45]
    return bool(re.match(
        r'^\s*[-–—,]?\s*(?:\d+(?:\.\d+)?\s?(?:pack|pcs|pieces|piece)\b|(?:pack|pkt|box|carton)\s+of\s+\d+(?:\.\d+)?\b)',
        following,
        re.I,
    ))


def parse_snippet_price(title: str, content: str) -> dict[str, Any]:
    text = f'{title}\n{content or ""}'
    candidates: list[dict[str, Any]] = []
    for match in PRICE_RE.finditer(text):
        raw = match.group(0).strip()
        value = float(match.group(1).replace(',', ''))
        before = text[max(0, match.start() - 35):match.start()].lower()
        after = text[match.end():match.end() + 30].lower()
        context = text[max(0, match.start() - 60):match.end() + 60].replace('\n', ' ')
        excluded = bool(re.search(r'\b(was|save|rrp|original|regular)\b[:\s]*$', before[-25:]))
        excluded = excluded or non_price_context(text, match.start(), match.end())
        candidates.append({'value': value, 'raw': raw, 'context': context.strip(), 'excluded': excluded, 'after': after})
    usable = [c for c in candidates if not c['excluded']]
    if not usable:
        return {'price': None, 'price_text': None, 'price_confidence': 0.0, 'ambiguous': False}
    chosen = usable[0]
    distinct = {c['value'] for c in usable}
    ambiguous = len(distinct) > 1
    confidence = 0.65 if not ambiguous else 0.45
    return {
        'price': chosen['value'],
        'price_text': chosen['context'][:300],
        'price_confidence': confidence,
        'ambiguous': ambiguous,
    }


def supplemental_price_from_results(product_title: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    """Find a price for a product title inside any returned search result snippet.

    Tavily often returns a WS category page whose snippet contains "Product title. $12.99"
    even when the product-result snippet itself has no price. This uses only Tavily-returned
    title/content text and does not fetch the category or product page.
    """
    title = clean_ws_title(product_title)
    if len(title) < 8:
        return {'price': None, 'price_text': None, 'price_confidence': 0.0, 'ambiguous': False, 'supplemental_url': None}
    pattern = re.escape(title)
    pattern = pattern.replace(r'\ ', r'\s+')
    try:
        title_re = re.compile(pattern, re.I)
    except re.error:
        return {'price': None, 'price_text': None, 'price_confidence': 0.0, 'ambiguous': False, 'supplemental_url': None}
    target_quantity = quantity_signature(title)
    for result in results:
        text = f"{result.get('title') or ''}\n{result.get('content') or ''}"
        match = title_re.search(text)
        if not match:
            continue
        if has_pack_quantity_suffix(text, match.end()):
            continue
        matched_window = text[match.start():min(len(text), match.end() + 45)]
        matched_quantity = quantity_signature(matched_window)
        if target_quantity and matched_quantity and target_quantity != matched_quantity:
            continue
        near = nearest_price(text, match.start(), match.end(), max_distance=60)
        if near is not None:
            return {
                'price': near['value'],
                'price_text': (title + ' ' + near['context'])[:300],
                'price_confidence': 0.70,
                'ambiguous': False,
                'supplemental_url': result.get('url'),
            }
    return {'price': None, 'price_text': None, 'price_confidence': 0.0, 'ambiguous': False, 'supplemental_url': None}


def insert_search_query_audit(
    con: sqlite3.Connection,
    run_id: int,
    competitor_product_id: int,
    query: str,
    query_number: int,
    response: dict[str, Any],
    response_path: str | None,
    product_results_count: int,
) -> None:
    usage = response.get('usage') or {}
    reported = usage.get('credits')
    cache_hit = bool(response.get('_cache_hit'))
    estimated = 0.0 if cache_hit else 1.0
    con.execute(
        """
        INSERT INTO search_queries(
            run_id, competitor_product_id, query, query_number, credits_reported, credits_estimated,
            results_count, product_results_count, response_path, cache_hit, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, competitor_product_id, query, query_number, reported, estimated,
            len(response.get('results') or []), product_results_count, response_path,
            1 if cache_hit else 0, utc_now(),
        ),
    )
    con.commit()


def product_results(response: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for index, item in enumerate(response.get('results') or [], start=1):
        url = item.get('url') or ''
        if not is_ws_product_url(url):
            continue
        rows.append({**item, '_rank': index})
    return rows


def store_search_result(
    con: sqlite3.Connection,
    run_id: int,
    ws_retailer_id: int,
    competitor: sqlite3.Row,
    query: str,
    query_number: int,
    result: dict[str, Any],
    all_results: list[dict[str, Any]] | None = None,
) -> int:
    title = clean_ws_title(result.get('title') or '')
    content = (result.get('content') or '').strip()
    price_info = result.get('_forced_price_info') or parse_snippet_price(result.get('title') or '', content)
    if price_info['price'] is None and all_results:
        price_info = supplemental_price_from_results(title, all_results)
    evidence = f"{title}\n{content}".strip()
    if price_info.get('supplemental_url'):
        evidence += "\nSupplemental price evidence: " + (price_info.get('price_text') or '')
    evidence = evidence[:1500]
    existing = con.execute(
        "SELECT * FROM products WHERE retailer_id=? AND product_url=? AND source='search'",
        (ws_retailer_id, result.get('url')),
    ).fetchone()
    guarded_price = None
    price_overwrite_guarded = False
    if (
        existing is not None
        and existing['price'] is not None
        and (
            price_info['price'] is None
            or price_info.get('supplemental_url')
            or price_info.get('ambiguous')
        )
    ):
        guarded_price = float(price_info['price']) if price_info['price'] is not None else None
        price_overwrite_guarded = True
    metadata = {
        'query': query,
        'query_number': query_number,
        'result_rank': result.get('_rank'),
        'tavily_score': result.get('score'),
        'price_text': price_info['price_text'],
        'price_confidence': price_info['price_confidence'],
        'price_ambiguous': price_info['ambiguous'],
        'supplemental_price_url': price_info.get('supplemental_url'),
        'price_overwrite_guarded': price_overwrite_guarded,
        'guarded_supplemental_price': guarded_price,
        'competitor_product_id': int(competitor['id']),
    }
    name = title or str(competitor['name'])
    inferred_brand = 'WS' if name.lower().startswith(('ws ', 'warehouse stationery')) else None
    item = {
        'product_url': result.get('url'),
        'name': name,
        'brand': inferred_brand,
        'price': existing['price'] if price_overwrite_guarded else price_info['price'],
        'currency': 'NZD' if price_info['price'] is not None else None,
        'availability': None,
        'source': 'search',
        'evidence_text': evidence,
        'source_date': utc_now(),
        'source_metadata_json': json.dumps(metadata, ensure_ascii=False),
        'brand_segment': brand_segment(inferred_brand, name),
    }
    product_id = upsert_product(con, ws_retailer_id, item)
    if price_info['price'] is not None:
        insert_price_observation(con, run_id, product_id, price_info['price'], None)
    return product_id


def price_hydration_for_url(con: sqlite3.Connection, ws_retailer_id: int, url: str) -> dict[str, Any]:
    """Find existing same-URL price evidence without fetching the WS site."""
    target = canonical_product_url(url)
    rows = list(con.execute(
        "SELECT * FROM products WHERE retailer_id=? AND product_url IS NOT NULL AND price IS NOT NULL",
        (ws_retailer_id,),
    ))
    donors = [row for row in rows if canonical_product_url(row['product_url']) == target]
    for source in ('manual_csv', 'jsonld', 'search'):
        source_rows = [row for row in donors if row['source'] == source]
        if not source_rows:
            continue
        donor = sorted(source_rows, key=lambda row: row['source_date'] or '', reverse=True)[0]
        confidence = 0.65
        try:
            confidence = float(json.loads(donor['source_metadata_json'] or '{}').get('price_confidence') or confidence)
        except Exception:
            pass
        return {
            'price': donor['price'],
            'currency': donor['currency'] or 'NZD',
            'price_confidence': confidence,
            'price_text': f"Hydrated from existing {source} row {int(donor['id'])}",
            'source_date': donor['source_date'],
            'donor_product_id': int(donor['id']),
            'donor_source': source,
        }
    return {
        'price': None,
        'currency': None,
        'price_confidence': 0.0,
        'price_text': None,
        'source_date': None,
        'donor_product_id': None,
        'donor_source': None,
    }


def search_row_for_canonical_url(con: sqlite3.Connection, ws_retailer_id: int, url: str) -> sqlite3.Row | None:
    target = canonical_product_url(url)
    rows = list(con.execute(
        "SELECT * FROM products WHERE retailer_id=? AND source='search' AND product_url IS NOT NULL",
        (ws_retailer_id,),
    ))
    for row in rows:
        if canonical_product_url(row['product_url']) == target:
            return row
    return None


def store_sitemap_candidate(
    con: sqlite3.Connection,
    run_id: int,
    ws_retailer_id: int,
    competitor: sqlite3.Row,
    url: str,
    query_variant: str,
    result_rank: int,
    relevance: float,
) -> int:
    """Store a cached-sitemap catalogue candidate, preserving existing price evidence.

    This performs no network access. Missing prices intentionally remain missing; a
    same-URL manual/JSON-LD/historical row may hydrate them when available.
    """
    canonical_url = canonical_product_url(url)
    existing = search_row_for_canonical_url(con, ws_retailer_id, canonical_url or url)
    hydration = price_hydration_for_url(con, ws_retailer_id, canonical_url or url)
    if existing is not None:
        if existing['price'] is None and hydration['price'] is not None:
            try:
                metadata = json.loads(existing['source_metadata_json'] or '{}')
            except Exception:
                metadata = {}
            metadata.update({
                'retrieval_source': 'ws_sitemap',
                'query_variant': query_variant,
                'result_rank': result_rank,
                'sitemap_relevance': relevance,
                'price_confidence': hydration['price_confidence'],
                'hydrated_from_product_id': hydration['donor_product_id'],
                'hydrated_from_source': hydration['donor_source'],
            })
            con.execute(
                'UPDATE products SET price=?, currency=?, source_date=?, source_metadata_json=?, last_seen_at=? WHERE id=?',
                (
                    hydration['price'], hydration['currency'], hydration['source_date'] or utc_now(),
                    json.dumps(metadata, ensure_ascii=False), utc_now(), int(existing['id']),
                ),
            )
            con.commit()
            insert_price_observation(con, run_id, int(existing['id']), hydration['price'], None)
        return int(existing['id'])

    title = ws_slug_title(canonical_url or url)
    metadata = {
        'retrieval_source': 'ws_sitemap',
        'query_variant': query_variant,
        'result_rank': result_rank,
        'sitemap_relevance': relevance,
        'price_confidence': hydration['price_confidence'],
        'price_ambiguous': False,
        'hydrated_from_product_id': hydration['donor_product_id'],
        'hydrated_from_source': hydration['donor_source'],
        'competitor_product_id': int(competitor['id']),
    }
    price_note = hydration['price_text'] or 'No existing price evidence; price intentionally left blank.'
    item = {
        'product_url': canonical_url or url,
        'name': title,
        'brand': 'WS' if title.lower().startswith('ws ') else None,
        'price': hydration['price'],
        'currency': hydration['currency'],
        'availability': None,
        'source': 'search',
        'evidence_text': f'WS sitemap catalogue candidate. {price_note}',
        'source_date': hydration['source_date'] or utc_now(),
        'source_metadata_json': json.dumps(metadata, ensure_ascii=False),
        'brand_segment': brand_segment('WS' if title.lower().startswith('ws ') else None, title),
    }
    product_id = upsert_product(con, ws_retailer_id, item)
    if hydration['price'] is not None:
        insert_price_observation(con, run_id, product_id, hydration['price'], None)
    return product_id


def load_cached_sitemap_urls(cache_dir: Path) -> list[str]:
    """Load already-cached WS sitemap product URLs; this performs no network access."""
    urls: list[str] = []
    if not cache_dir.exists():
        return urls
    for path in sorted(cache_dir.glob('sitemap_*product.xml*')):
        try:
            root = ET.fromstring(path.read_text(encoding='utf-8', errors='replace').encode('utf-8'))
        except Exception:
            continue
        for elem in root.iter():
            if elem.tag.rsplit('}', 1)[-1] == 'loc' and elem.text and '/p/' in elem.text:
                urls.append(elem.text.strip())
    return list(dict.fromkeys(urls))


def ws_slug_title(url: str) -> str:
    parts = urllib.parse.urlsplit(url).path.strip('/').split('/')
    slug = parts[-2] if len(parts) >= 2 else parts[-1]
    slug = re.sub(r'\.html?$', '', slug)
    return re.sub(r'\s+', ' ', slug.replace('-', ' ')).strip()


def _flexible_phrase_re(phrase: str) -> re.Pattern:
    tokens = [re.escape(t) for t in phrase.split() if t]
    return re.compile(r'(?i)\b' + r'[\s\-–—]+'.join(tokens) + r'\b(?!\s+(?:\d+\s?(?:pack|pcs|pieces|piece|pages|sheets)\b|\d+(?:\.\d+)?\s?(?:mm|cm|ml|m)\b))')


def nearest_price(text: str, start: int, end: int, max_distance: int = 60) -> dict[str, Any] | None:
    best = None
    for match in PRICE_RE.finditer(text):
        before = text[max(0, match.start() - 35):match.start()].lower()
        if re.search(r'\b(was|save|rrp|original|regular)\b[:\s]*$', before[-25:]):
            continue
        if non_price_context(text, match.start(), match.end()):
            continue
        if match.start() >= end:
            distance = match.start() - end
            direction = 0  # prefer prices after the product mention
        elif match.end() <= start:
            distance = start - match.end()
            direction = 1
        else:
            distance = 0
            direction = 0
        if distance > max_distance:
            continue
        value = float(match.group(1).replace(',', ''))
        context = text[max(0, match.start() - 55):match.end() + 55].replace('\n', ' ').strip()
        key = (distance, direction, match.start())
        if best is None or key < best[0]:
            best = (key, {'value': value, 'raw': match.group(0).strip(), 'context': context})
    return best[1] if best else None


def extract_sitemap_price_mentions(
    comp: sqlite3.Row,
    results: list[dict[str, Any]],
    sitemap_urls: list[str],
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Create product candidates when a category/search-result snippet mentions a known WS sitemap product.

    The sitemap files are local cached artifacts from the earlier approved sitemap test; no WS URL is
    fetched here. The price and evidence still come solely from Tavily-returned snippets.
    """
    if not sitemap_urls:
        return []
    # Import here to avoid making this search module part of the direct-fetch path.
    from .ws_candidates import select_ws_candidates
    from .matching import measurement_incompatible

    candidates = select_ws_candidates(comp['name'], sitemap_urls, 8)
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for url, candidate_relevance in candidates:
        if url in seen:
            continue
        title = ws_slug_title(url)
        if measurement_incompatible(comp['name'], title):
            continue
        phrase = re.sub(r'^ws\s+', '', title, flags=re.I).strip()
        if len(phrase.split()) < 3:
            continue
        phrase_re = _flexible_phrase_re(phrase)
        for result in results:
            text = f"{result.get('title') or ''}\n{result.get('content') or ''}"
            match = phrase_re.search(text)
            if not match:
                continue
            price = nearest_price(text, match.start(), match.end())
            if price is None:
                continue
            mention = text[match.start():match.end()].strip()
            context = text[max(0, match.start() - 70):min(len(text), match.end() + 190)].replace('\n', ' ').strip()
            # Keep the evidence narrow: exact product mention plus the nearest price context.
            content = f"{mention}\nNearest price evidence: {price['context']}\nSnippet context: {context}"
            found.append({
                'title': title,
                'url': url,
                'content': content,
                'score': result.get('score') or candidate_relevance,
                '_rank': result.get('_rank') or 99,
                '_sitemap_mention': True,
                '_forced_price_info': {
                    'price': price['value'],
                    'price_text': f"{mention} {price['context']}"[:300],
                    'price_confidence': 0.65,
                    'ambiguous': False,
                },
            })
            seen.add(url)
            break
        if len(found) >= limit:
            break
    return found


def compare_manual_search_prices(con: sqlite3.Connection, ws_retailer_id: int, search_product_ids: set[int] | None = None) -> dict[str, Any]:
    manual = list(con.execute(
        "SELECT * FROM products WHERE retailer_id=? AND source='manual_csv' ORDER BY id", (ws_retailer_id,)
    ))
    search = list(con.execute(
        "SELECT * FROM products WHERE retailer_id=? AND source='search' ORDER BY id", (ws_retailer_id,)
    ))
    if search_product_ids is not None:
        search = [row for row in search if int(row['id']) in search_product_ids]
    comparisons: list[dict[str, Any]] = []
    used_search: set[int] = set()
    for m in manual:
        candidates = []
        for s in search:
            if int(s['id']) in used_search:
                continue
            key = None
            if m['product_url'] and s['product_url'] and m['product_url'].split('?')[0] == s['product_url'].split('?')[0]:
                key = 'url'
            elif m['gtin13'] and s['gtin13'] and m['gtin13'] == s['gtin13']:
                key = 'gtin13'
            if key:
                candidates.append((key, 1.0, s))
        if not candidates:
            # Conservative fallback: exact normalized names only.
            for s in search:
                if int(s['id']) in used_search:
                    continue
                if norm_brand(m['name']) == norm_brand(s['name']):
                    candidates.append(('name_exact', 0.9, s))
        if not candidates:
            continue
        key, score, s = sorted(candidates, key=lambda x: x[1], reverse=True)[0]
        used_search.add(int(s['id']))
        manual_price = m['price']
        search_price = s['price']
        if manual_price is None or search_price is None:
            status = 'missing_price'
            delta = None
        else:
            delta = round(float(search_price) - float(manual_price), 4)
            status = 'match' if abs(delta) <= 0.01 else 'mismatch'
        comparisons.append({
            'key': key,
            'manual_product_id': int(m['id']),
            'search_product_id': int(s['id']),
            'manual_name': m['name'],
            'search_name': s['name'],
            'manual_price': manual_price,
            'search_price': search_price,
            'delta': delta,
            'status': status,
            'url': m['product_url'] or s['product_url'],
        })
    counts = {
        'compared': len(comparisons),
        'matches': sum(1 for c in comparisons if c['status'] == 'match'),
        'mismatches': sum(1 for c in comparisons if c['status'] == 'mismatch'),
        'missing_price': sum(1 for c in comparisons if c['status'] == 'missing_price'),
    }
    counts['match_rate'] = round(counts['matches'] / counts['compared'], 4) if counts['compared'] else None
    return {'counts': counts, 'comparisons': comparisons}
