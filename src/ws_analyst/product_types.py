from __future__ import annotations

import re

# Canonical product-type terms used both for search query construction and for
# distinguishing genuine same-type candidate rejections from unrelated search noise.
CORE_PRODUCT_TYPES: dict[str, tuple[str, ...]] = {
    'first aid kit': ('first aid',),
    'foldback clip': ('foldback', 'binder clip'),
    'memo cube': ('memo cube', 'note cube', 'cube refill', 'memo block'),
    'paper cup': ('paper cup', 'hot cup', 'disposable cup'),
    'whiteboard': ('whiteboard', 'white board'),
    'coloured card': ('coloured card', 'colored card', 'cardstock', 'card paper', 'cardboard'),
    'packaging tape': ('packaging tape', 'packing tape'),
    'shorthand notebook': ('shorthand notebook', 'notebook'),
    'year planner': ('year planner', 'planner'),
}


def norm_product_text(value: str | None) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', (value or '').lower())).strip()


def core_product_type(name: str | None) -> str | None:
    text = norm_product_text(name)
    if not text:
        return None
    for canonical, aliases in CORE_PRODUCT_TYPES.items():
        if canonical in text or any(alias in text for alias in aliases):
            return canonical
    return None


def same_core_product_type(competitor_name: str | None, candidate_name: str | None) -> bool:
    core = core_product_type(competitor_name)
    if not core:
        return False
    text = norm_product_text(candidate_name)
    return core in text or any(alias in text for alias in CORE_PRODUCT_TYPES[core])


def reorder_core_product_tokens(name: str, tokens: list[str]) -> list[str]:
    """Put the core product noun first and modifiers/materials after it.

    Example: "acrylic whiteboard magnetic" becomes "whiteboard acrylic magnetic".
    This is deliberate: materials such as acrylic/porcelain must never lead the
    query without the product noun.
    """
    core = core_product_type(name)
    if not core:
        return tokens
    core_tokens = core.split()
    remaining = [token for token in tokens if token not in core_tokens]
    return list(dict.fromkeys(core_tokens + remaining))
