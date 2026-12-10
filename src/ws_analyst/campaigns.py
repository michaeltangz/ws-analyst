from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .db import insert_campaign_page, insert_page_visit
from .placement import canonical_target_url, is_probable_product_url
from .extraction import canonical_ribbon_label, quantity_breaks_from_block, quantity_break_text, freebie_script_details
from .politeness import RateLimiter, fetch_robots, pipeline_user_agent, save_robots_snapshot

CAMPAIGN_TARGET_TYPES = {'promotion_category', 'category_or_campaign', 'search_or_campaign'}
CARD_START_RE = re.compile(
    r'<div\b(?=[^>]*\bclass=["\'][^"\']*\bproduct\b)(?=[^>]*\bdata-role=["\']product["\'])[^>]*>',
    re.IGNORECASE,
)
TAG_RE = re.compile(r'<[^>]+>')
PRICE_RE = re.compile(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)')


def strip_tags(value: str) -> str:
    return re.sub(r'\s+', ' ', html_lib.unescape(TAG_RE.sub(' ', value or ''))).strip()


def parse_money(text: str) -> float | None:
    match = PRICE_RE.search(html_lib.unescape(text or ''))
    if not match:
        return None
    try:
        return float(match.group(1).replace(',', ''))
    except ValueError:
        return None


def same_domain(url: str, site_url: str) -> bool:
    host = urllib.parse.urlsplit(url).netloc.lower().removeprefix('www.')
    site_host = urllib.parse.urlsplit(site_url).netloc.lower().removeprefix('www.')
    return bool(host) and host == site_host


def select_campaign_targets(
    placements: list[dict[str, Any]],
    site_url: str,
    max_pages: int = 8,
) -> list[dict[str, Any]]:
    """Select homepage campaign targets in placement order.

    Only same-domain campaign/category/search promotional targets are selected. Direct
    product links and non-campaign targets are excluded. Selection is deterministic:
    hero before tiles, then homepage position, matching the placement ordering used in
    the report.
    """
    surface_order = {'homepage_hero': 0, 'homepage_tile': 1}
    ordered = sorted(
        [x for x in placements if x.get('surface') in surface_order],
        key=lambda x: (surface_order.get(x.get('surface'), 9), int(x.get('position_index') or 999), x.get('name') or ''),
    )
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in ordered:
        target_type = item.get('target_type')
        url = canonical_target_url(item.get('url'), site_url)
        banner_medium = (item.get('banner_medium') or '').lower()
        if banner_medium in {'dt-hpcategory', 'm-hpcategory'}:
            continue
        if not url or target_type not in CAMPAIGN_TARGET_TYPES or is_probable_product_url(url):
            continue
        campaign_text = ' '.join(str(item.get(key) or '') for key in ('name', 'title', 'alt', 'url')).lower()
        explicit_campaign_medium = banner_medium in {'hptile', 'dt-hp-half', 'dt-redbar'}
        explicit_campaign_type = target_type in {'promotion_category', 'search_or_campaign'}
        campaign_wording = any(term in campaign_text for term in ('deal', 'special', 'clearance', 'save', 'sale', 'promotion'))
        if not (explicit_campaign_medium or explicit_campaign_type or campaign_wording):
            continue
        if not same_domain(url, site_url):
            continue
        key = url.rstrip('/').lower()
        if key in seen:
            continue
        seen.add(key)
        selected.append({
            'url': url,
            'campaign_name': (item.get('name') or item.get('title') or item.get('alt') or url).strip(),
            'homepage_surface': item.get('surface'),
            'homepage_position': item.get('position_index'),
            'target_type': target_type,
            'campaign_order': len(selected) + 1,
        })
        if len(selected) >= max_pages:
            break
    return selected


def _attr(tag: str, name: str) -> str:
    match = re.search(r'\b' + re.escape(name) + r'\s*=\s*(["\'])(.*?)\1', tag, re.IGNORECASE | re.DOTALL)
    return html_lib.unescape(match.group(2)).strip() if match else ''


def _first_href(block: str, product_code: str) -> str:
    anchors = re.findall(r'<a\b[^>]*\bhref\s*=\s*(["\'])(.*?)\1[^>]*>', block, re.IGNORECASE | re.DOTALL)
    candidates = [html_lib.unescape(value).strip() for _quote, value in anchors]
    if product_code:
        for href in candidates:
            if product_code in href:
                return href
    for href in candidates:
        if href and not href.lower().startswith(('javascript:', '#')):
            return href
    return ''


def _title_from_block(block: str) -> str:
    title_match = re.search(
        r'<span\b(?=[^>]*\bclass=["\'][^"\']*widget-productlist-title)[^>]*>(.*?)</span>',
        block,
        re.IGNORECASE | re.DOTALL,
    )
    if title_match:
        return strip_tags(title_match.group(1))
    anchor_match = re.search(r'<a\b[^>]*>(.*?)</a>', block, re.IGNORECASE | re.DOTALL)
    return strip_tags(anchor_match.group(1)) if anchor_match else ''


def _price_from_block(block: str) -> float | None:
    price_match = re.search(
        r'<span\b(?=[^>]*\bclass=["\'][^"\']*widget-productlist-price-inc)[^>]*>(.*?)</span>\s*</span>',
        block,
        re.IGNORECASE | re.DOTALL,
    )
    if price_match:
        price = parse_money(strip_tags(price_match.group(1)))
        if price is not None:
            return price
    item_price = re.search(
        r'<span\b(?=[^>]*\bclass=["\'][^"\']*item-price)[^>]*>(.*?)</span>',
        block,
        re.IGNORECASE | re.DOTALL,
    )
    return parse_money(strip_tags(item_price.group(1))) if item_price else None


def _ribbon_label(block: str) -> str | None:
    ribbon = re.search(r'<img[^>]+class=["\'][^"\']*product-ribbon-img[^"\']*["\'][^>]+src=["\']([^"\']+)', block, re.IGNORECASE)
    if not ribbon:
        ribbon = re.search(r'<img[^>]+src=["\']([^"\']*ribbons/[^"\']+)', block, re.IGNORECASE)
    return canonical_ribbon_label(ribbon.group(1)) if ribbon else None


def parse_campaign_product_cards(
    html: str,
    page_url: str,
    max_cards: int = 24,
) -> list[dict[str, Any]]:
    """Parse the first product cards from a rendered campaign/category page.

    This intentionally uses the same rendered product-card markup as the promotions
    page but is deterministic and fixture-testable. No pagination or infinite-scroll
    content beyond the supplied rendered HTML is considered.
    """
    starts = list(CARD_START_RE.finditer(html or ''))
    freebie = freebie_script_details(html)
    rows: list[dict[str, Any]] = []
    for index, match in enumerate(starts[:max_cards], 1):
        end = starts[index].start() if index < len(starts) else len(html)
        block = html[match.start():end]
        opening_tag = match.group(0)
        product_code = _attr(opening_tag, 'data-product-code')
        href = _first_href(block, product_code)
        product_url = canonical_target_url(href, page_url)
        name = _title_from_block(block)
        if not product_url or not name or not is_probable_product_url(product_url):
            continue
        ribbon_label = _ribbon_label(block)
        quantity_text = quantity_break_text(quantity_breaks_from_block(block))
        offer_text = quantity_text or (freebie['offer_text'] if ribbon_label == 'FREEBIE' else None) or ribbon_label or 'CAMPAIGN PLACEMENT'
        promo_end = freebie['end_date'] if product_code in freebie['target_codes'] else None
        rows.append({
            'product_name': name[:500],
            'product_url': product_url,
            'canonical_product_url': product_url,
            'product_code': product_code or None,
            'sku': product_code or None,
            'sale_price': _price_from_block(block),
            'regular_price': None,
            'discount_text': quantity_text,
            'discount_percent': None,
            'promo_label': ribbon_label or 'CAMPAIGN PLACEMENT',
            'promo_text': offer_text,
            'start_date': None,
            'end_date': promo_end,
            'promo_start': None,
            'promo_end': promo_end,
            'currency': 'NZD',
            'surface': 'category_promo',
            'position_index': index,
        })
    return rows


def product_code_from_url(url: str | None) -> str | None:
    if not url:
        return None
    match = re.search(r'-(\d{5,})(?:\.html?)?/?$', urllib.parse.urlsplit(url).path.rstrip('/'))
    return match.group(1) if match else None


def product_key_from_url(url: str | None, fallback: str | None = None, sku: str | None = None) -> str:
    return product_identity_keys(url, fallback, sku)[0]


def product_identity_keys(url: str | None, fallback: str | None = None, sku: str | None = None) -> list[str]:
    """Ordered dedupe keys: canonical URL, then SKU/product code, then slug.

    The URL key is primary when present. SKU keys are retained as aliases so the same
    product reached through a different canonical-looking path still dedupes across
    campaign pages. The slug/name key is only a last-resort fallback.
    """
    keys: list[str] = []
    if url:
        parts = urllib.parse.urlsplit(url)
        path = parts.path.rstrip('/').lower()
        host = parts.netloc.lower().removeprefix('www.')
        if host and path:
            query = f'?{parts.query.lower()}' if parts.query else ''
            keys.append(f'url:{host}{path}{query}')
    code = (sku or '').strip() or product_code_from_url(url)
    if code:
        keys.append(f'sku:{code.strip().upper()}')
    if not keys:
        keys.append('slug:' + re.sub(r'\s+', ' ', (fallback or '').strip().lower()))
    return keys


def annotate_campaign_products(
    campaigns: list[dict[str, Any]],
    existing_compared_keys: set[str],
    max_new_products: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deduplicate campaign products and assign enrichment/matching status.

    Existing /promotions products are always marked compared because they do not add
    enrichment or matcher cost. New unique products are selected by card-position
    rounds across campaigns: position 1 for every campaign in homepage order, then
    position 2, and so on. The first occurrence in that round-robin order is the canonical
    unique-product occurrence. This avoids early campaigns consuming the entire cap before
    later campaigns are considered. Canonical URL is the primary dedupe key, with
    SKU/product-code aliases and a slug fallback.
    """
    alias_to_key: dict[str, str] = {}
    unique: dict[str, dict[str, Any]] = {}
    occurrences: list[dict[str, Any]] = []
    sequence = 0

    for campaign in sorted(campaigns, key=lambda x: int(x.get('campaign_order') or 999)):
        campaign_order = int(campaign.get('campaign_order') or 999)
        for card in sorted(campaign.get('cards') or [], key=lambda x: int(x.get('position_index') or 999)):
            sequence += 1
            position = int(card.get('position_index') or 999)
            identity_keys = product_identity_keys(
                card.get('canonical_product_url') or card.get('product_url'),
                card.get('product_name'),
                card.get('sku') or card.get('product_code'),
            )
            matched_keys = [alias_to_key[key] for key in identity_keys if key in alias_to_key]
            if matched_keys:
                key = matched_keys[0]
                for identity_key in identity_keys:
                    alias_to_key.setdefault(identity_key, key)
            else:
                key = identity_keys[0]
                unique[key] = {
                    'identity_keys': set(identity_keys),
                    'position_keys': [],
                    'first_sequence': sequence,
                }
                for identity_key in identity_keys:
                    alias_to_key[identity_key] = key
            if key in unique:
                unique[key]['identity_keys'].update(identity_keys)
                unique[key]['position_keys'].append((position, campaign_order, sequence))
            row = dict(card)
            row.update({
                'campaign_page_id': campaign.get('campaign_page_id'),
                'campaign_order': campaign.get('campaign_order'),
                'dedupe_key': key,
                '_sequence': sequence,
            })
            occurrences.append(row)

    existing_keys: set[str] = set()
    new_infos: list[dict[str, Any]] = []
    for key, info in unique.items():
        if any(identity_key in existing_compared_keys for identity_key in info['identity_keys']):
            existing_keys.add(key)
        else:
            new_infos.append({
                'key': key,
                'round_robin_key': min(info['position_keys'] or [(999, 999, info['first_sequence'])]),
                'first_sequence': info['first_sequence'],
            })
    new_infos.sort(key=lambda x: (x['round_robin_key'], x['first_sequence']))
    selected_new_keys = {x['key'] for x in new_infos[:max_new_products]}
    selection_rank = {x['key']: rank for rank, x in enumerate(new_infos[:max_new_products], 1)}
    canonical_sequence_by_key = {
        key: min(info['position_keys'] or [(999, 999, info['first_sequence'])])[2]
        for key, info in unique.items()
    }

    key_status: dict[str, str] = {}
    for key in unique:
        if key in existing_keys or key in selected_new_keys:
            key_status[key] = 'compared'
        else:
            key_status[key] = 'captured_not_compared'

    annotated: list[dict[str, Any]] = []
    stats = {
        'captured': 0,
        'compared': 0,
        'captured_not_compared': 0,
        'new_unique': 0,
        'duplicate_occurrences': 0,
        'eligible_new_unique': len(new_infos),
        'selected_new_unique': len(selected_new_keys),
        'new_unique_captured_not_compared': len(new_infos) - len(selected_new_keys),
    }
    counted_new_unique: set[str] = set()
    for row in occurrences:
        key = row['dedupe_key']
        status = key_status[key]
        stats['captured'] += 1
        stats[status] += 1
        is_canonical_occurrence = int(row['_sequence']) == int(canonical_sequence_by_key.get(key) or 0)
        if not is_canonical_occurrence:
            stats['duplicate_occurrences'] += 1
        is_new_unique = is_canonical_occurrence and key not in existing_keys and key not in counted_new_unique
        if is_new_unique:
            counted_new_unique.add(key)
        clean_row = {k: v for k, v in row.items() if not k.startswith('_')}
        clean_row.update({
            'compare_status': status,
            'is_new_unique': 1 if is_new_unique else 0,
            'round_robin_selection_rank': selection_rank.get(key),
        })
        annotated.append(clean_row)
    stats['new_unique'] = len(counted_new_unique)
    return annotated, stats


def redirected_url_skip_reason(policy: Any, original_url: str, final_url: str | None, site_url: str) -> str | None:
    """Return the redirect-related skip reason required before using a campaign page."""
    final = final_url or original_url
    if not same_domain(final, site_url):
        return 'redirected_off_domain'
    if final != original_url and not policy.allowed(final):
        return 'robots_disallowed_final_url'
    return None


def collect_campaign_pages(
    con,
    run_id: int,
    retailer_id: int,
    site: dict[str, Any],
    targets: list[dict[str, Any]],
    data_dir: Path,
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Politely capture selected campaign pages and parse first-viewport product cards."""
    polite = config['politeness']
    campaign_cfg = config.get('campaign_capture', {})
    max_cards = int(campaign_cfg.get('max_cards_per_page', 24))
    limiter = RateLimiter(float(polite['min_delay_seconds']), float(polite['max_delay_seconds']))
    user_agent = pipeline_user_agent(config)
    policy = fetch_robots(site['website'], timeout=int(polite['request_timeout_seconds']), user_agent=user_agent)
    save_robots_snapshot(policy, data_dir, 'officemax', run_id)
    summary = {'targets': len(targets), 'captured': 0, 'skipped': 0, 'errors': [], 'robots_error': policy.error}
    results: list[dict[str, Any]] = []
    if policy.error:
        for target in targets:
            campaign_page_id = insert_campaign_page(con, run_id, retailer_id, None, target, None, 'skipped', f'robots check failed conservatively: {policy.error}', 0)
            results.append({**target, 'campaign_page_id': campaign_page_id, 'capture_status': 'skipped', 'skip_reason': policy.error, 'cards': []})
        summary['skipped'] = len(targets)
        summary['errors'].append(f'robots check failed conservatively: {policy.error}')
        return results, summary

    run_dir = data_dir / f'run_{run_id}' / 'officemax'
    run_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=config['browser']['executable_path'])
        context = browser.new_context(viewport={'width': 1440, 'height': 1200}, user_agent=user_agent)
        page = context.new_page()
        try:
            for target in targets:
                url = target['url']
                final_url = None
                status = None
                error = None
                skip_reason = None
                html_path = None
                screenshot_path = None
                cards: list[dict[str, Any]] = []
                page_id = None
                if not policy.allowed(url):
                    skip_reason = 'robots_disallowed_original_url'
                else:
                    limiter.wait(url, policy.crawl_delay)
                    try:
                        response = page.goto(url, wait_until='domcontentloaded', timeout=45_000)
                        status = response.status if response else None
                        final_url = page.url
                        try:
                            page.wait_for_load_state('networkidle', timeout=8_000)
                        except PlaywrightTimeoutError:
                            pass
                        page.wait_for_timeout(1_000)
                        skip_reason = redirected_url_skip_reason(policy, url, final_url, site['website'])
                        if skip_reason:
                            pass
                        elif status is not None and status >= 400:
                            skip_reason = f'http_status_{status}'
                        else:
                            rendered = page.content()
                            stem = f"campaign_{int(target.get('campaign_order') or 0):02d}_{re.sub(r'[^A-Za-z0-9_.-]+', '-', url).strip('-')[:100]}"
                            html_file = run_dir / f'{stem}.html'
                            html_file.write_text(rendered, encoding='utf-8')
                            html_path = str(html_file)
                            screenshot_file = run_dir / f'{stem}.png'
                            try:
                                page.screenshot(path=str(screenshot_file), full_page=True, timeout=20_000)
                                screenshot_path = str(screenshot_file)
                            except Exception as exc:
                                error = f'screenshot_error:{type(exc).__name__}'
                            cards = parse_campaign_product_cards(rendered, final_url or url, max_cards=max_cards)
                            if not cards:
                                skip_reason = 'no_extractable_product_cards'
                    except Exception as exc:
                        skip_reason = f'visit_error:{type(exc).__name__}:{str(exc)[:160]}'
                if skip_reason and skip_reason.startswith('robots_disallowed'):
                    page_id = insert_page_visit(con, run_id, retailer_id, url, status, None, None, True, skip_reason)
                elif html_path or screenshot_path or skip_reason:
                    page_id = insert_page_visit(con, run_id, retailer_id, url, status, screenshot_path, html_path, False, skip_reason or error)
                capture_status = 'captured' if cards else 'skipped'
                campaign_page_id = insert_campaign_page(
                    con, run_id, retailer_id, page_id, target, final_url, capture_status, skip_reason, len(cards),
                )
                result = dict(target)
                result.update({
                    'campaign_page_id': campaign_page_id,
                    'page_id': page_id,
                    'final_url': final_url,
                    'capture_status': capture_status,
                    'skip_reason': skip_reason,
                    'html_path': html_path,
                    'screenshot_path': screenshot_path,
                    'cards': cards,
                })
                results.append(result)
                if cards:
                    summary['captured'] += 1
                else:
                    summary['skipped'] += 1
                    summary['errors'].append(f"{url}: {skip_reason or 'not captured'}")
        finally:
            context.close()
            browser.close()
    return results, summary
