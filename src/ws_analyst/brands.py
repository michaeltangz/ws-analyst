from __future__ import annotations

import re

HOUSE_BRAND_NORMS = {'officemax', 'ws', 'warehousestationery'}


def norm_brand(value: str | None) -> str:
    return re.sub(r'[^a-z0-9]+', '', (value or '').lower())


def is_house_brand(brand: str | None, name: str | None = None) -> bool:
    b = norm_brand(brand)
    if b in HOUSE_BRAND_NORMS:
        return True
    n = norm_brand(name)
    return n.startswith('officemax') or n.startswith('warehousestationery') or n.startswith('ws')


def brand_segment(brand: str | None, name: str | None = None) -> str:
    if is_house_brand(brand, name):
        return 'house_brand'
    if norm_brand(brand):
        return 'branded'
    return 'unknown'
