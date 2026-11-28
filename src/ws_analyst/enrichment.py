from __future__ import annotations

import html as html_lib
import json
import re
import sqlite3
import urllib.parse
from typing import Any, Iterable

from .db import insert_price_observation, upsert_product

JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)


def gtin_check_digit_ok(digits: str) -> bool:
    if not digits.isdigit() or len(digits) < 8:
        return False
    total = 0
    for index, char in enumerate(reversed(digits[:-1])):
        n = int(char)
        total += n * (3 if index % 2 == 0 else 1)
    return (10 - total % 10) % 10 == int(digits[-1])


def normalize_gtin13(value: Any) -> str | None:
    if value is None:
        return None
    digits = re.sub(r'\D', '', str(value))
    if len(digits) == 12:
        candidate = '0' + digits
        return candidate if gtin_check_digit_ok(candidate) else None
    if len(digits) == 13:
        return digits if gtin_check_digit_ok(digits) else None
    return None


def jsonld_blocks(html: str) -> list[Any]:
    blocks: list[Any] = []
    for match in JSONLD_RE.finditer(html):
        text = html_lib.unescape(match.group(1)).strip()
        text = re.sub(r'^\s*<!--|-->\s*$', '', text).strip()
        if not text:
            continue
        try:
            blocks.append(json.loads(text))
        except Exception:
            continue
    return blocks


def type_names(obj: dict[str, Any]) -> list[str]:
    value = obj.get('@type')
    if isinstance(value, list):
        return [str(x).lower() for x in value]
    return [str(value).lower()] if value else []


def walk_jsonld(obj: Any) -> Iterable[dict[str, Any]]:
    if isinstance(obj, list):
        for item in obj:
            yield from walk_jsonld(item)
    elif isinstance(obj, dict):
        yield obj
        for key in ('@graph', 'itemListElement', 'mainEntity'):
            if key in obj:
                yield from walk_jsonld(obj[key])


def product_nodes(blocks: list[Any]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for block in blocks:
        for obj in walk_jsonld(block):
            if 'product' in type_names(obj):
                nodes.append(obj)
    return nodes


def first_value(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def text_value(value: Any) -> str | None:
    value = first_value(value)
    if isinstance(value, dict):
        value = value.get('name') or value.get('@id')
    if value is None:
        return None
    return str(value).strip() or None


def number_value(value: Any) -> float | None:
    value = first_value(value)
    if isinstance(value, dict):
        value = value.get('price') or value.get('value')
    if value is None:
        return None
    try:
        return float(str(value).replace('$', '').replace(',', '').strip())
    except Exception:
        return None


def extract_product_jsonld(html: str, fallback_url: str) -> tuple[dict[str, Any] | None, str | None]:
    nodes = product_nodes(jsonld_blocks(html))
    if not nodes:
        return None, 'no_product_jsonld'
    node = nodes[0]
    offers = first_value(node.get('offers')) or {}
    if not isinstance(offers, dict):
        offers = {}
    gtin_raw = (
        node.get('gtin13') or node.get('gtin') or node.get('gtin14') or node.get('gtin12') or node.get('gtin8')
    )
    product_url = urllib.parse.urljoin(fallback_url, text_value(node.get('url')) or fallback_url)
    parts = urllib.parse.urlsplit(product_url)
    product_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or '/', parts.query, ''))
    item = {
        'product_url': product_url,
        'product_code': text_value(node.get('sku')) or text_value(node.get('productID')),
        'name': text_value(node.get('name')),
        'brand': text_value(node.get('brand')),
        'sku': text_value(node.get('sku')),
        'gtin_raw': str(first_value(gtin_raw)) if first_value(gtin_raw) is not None else None,
        'gtin13': normalize_gtin13(gtin_raw),
        'mpn': text_value(node.get('mpn')),
        'price': number_value(offers.get('price')),
        'currency': text_value(offers.get('priceCurrency')),
        'availability': text_value(offers.get('availability')),
        'source': 'jsonld',
        'jsonld_json': json.dumps(node, ensure_ascii=False)[:20000],
    }
    if not item['name']:
        return None, 'product_jsonld_missing_name'
    return item, None


def upsert_jsonld_product(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    product_url: str,
    html: str,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    item, error = extract_product_jsonld(html, product_url)
    if item is None:
        return None, None, error
    if not item.get('product_url'):
        item['product_url'] = product_url
    product_id = upsert_product(con, retailer_id, item)
    insert_price_observation(con, run_id, product_id, item.get('price'), item.get('availability'))
    return product_id, item, None
