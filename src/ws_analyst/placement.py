from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from .db import utc_now

PLACEMENT_SURFACES = {'homepage_hero', 'homepage_tile', 'promotions_page', 'category_promo'}
TRACKING_PARAMS = {
    'banner_source', 'banner_medium', 'banner_campaign', 'banner_id',
    'utm_source', 'utm_medium', 'utm_campaign', 'campaigncode', 'searchid', 'searchpos',
}


def placement_artifact_path(html_path: Path) -> Path:
    text = str(html_path)
    if text.endswith('.html'):
        return Path(text[:-5] + '.placements.json')
    return html_path.with_suffix(html_path.suffix + '.placements.json')


def canonical_target_url(url: str | None, base_url: str) -> str | None:
    if not url:
        return None
    absolute = urllib.parse.urljoin(base_url, url.strip())
    parts = urllib.parse.urlsplit(absolute)
    if parts.scheme not in ('http', 'https'):
        return None
    query = [
        (key, value) for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in TRACKING_PARAMS
    ]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or '/', urllib.parse.urlencode(query), ''))


def is_probable_product_url(url: str | None) -> bool:
    if not url:
        return False
    path = urllib.parse.urlsplit(url).path.rstrip('/')
    return bool(re.search(r'-\d{5,}(?:\.html?)?$', path))


def target_type_for_url(url: str | None) -> str:
    if not url:
        return 'unknown'
    parts = urllib.parse.urlsplit(url)
    path = parts.path.rstrip('/').lower()
    query = urllib.parse.parse_qs(parts.query)
    if is_probable_product_url(url):
        return 'product'
    if path == '/promotions':
        return 'promotion_category' if query.get('cat') else 'promotions_page'
    if path.startswith('/search'):
        return 'search_or_campaign'
    if path:
        return 'category_or_campaign'
    return 'unknown'


def clean_region(raw: dict[str, Any] | None) -> dict[str, float] | None:
    if not raw:
        return None
    try:
        region = {key: round(float(raw.get(key, 0.0)), 1) for key in ('x', 'y', 'width', 'height')}
    except (TypeError, ValueError):
        return None
    if region['width'] <= 0 or region['height'] <= 0:
        return None
    region['coordinate_space'] = 'document_css_pixels'
    return region


def placement_key(item: dict[str, Any], base_url: str) -> tuple[str, str]:
    return (
        canonical_target_url(item.get('url'), base_url) or '',
        (item.get('slot') or '').strip().lower(),
    )


def prepare_surface_placements(raw_items: list[dict[str, Any]], surface: str, base_url: str) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_items:
        url = canonical_target_url(raw.get('url'), base_url)
        if not url:
            continue
        item = dict(raw)
        item['url'] = url
        item['surface'] = surface
        item['target_type'] = target_type_for_url(url)
        item['screenshot_region'] = clean_region(item.get('screenshot_region'))
        key = placement_key(item, base_url)
        if key in seen:
            # Prefer the duplicate carrying useful text/title evidence.
            existing = next((x for x in prepared if placement_key(x, base_url) == key), None)
            if existing is not None and not existing.get('name') and item.get('name'):
                existing['name'] = item.get('name')
            continue
        seen.add(key)
        prepared.append(item)
    for index, item in enumerate(prepared, 1):
        item['position_index'] = index
    return prepared


PROMOTIONS_PAGE_SCRIPT = r'''() => {
function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {x: r.left + window.scrollX, y: r.top + window.scrollY, width: r.width, height: r.height};
}
const rows = [];
for (const [domIndex, el] of [...document.querySelectorAll('.product[data-role="product"]')].entries()) {
  const code = el.getAttribute('data-product-code') || '';
  const links = [...el.querySelectorAll('a[href]')];
  const link = links.find(a => code && a.href.includes(code)) ||
    links.find(a => (a.textContent || '').trim().length > 10) || links[0];
  const titleEl = el.querySelector('.widget-productlist-title') || el.querySelector('[class*="title"]');
  rows.push({
    surface: 'promotions_page',
    dom_index: domIndex,
    product_code: code,
    name: ((titleEl && titleEl.textContent) || (link && link.textContent) || '').trim().replace(/\s+/g, ' '),
    url: link ? link.href : '',
    slot: code,
    screenshot_region: rectOf(el)
  });
}
return rows;
}'''


HOMEPAGE_SCRIPT = r'''() => {
function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {x: r.left + window.scrollX, y: r.top + window.scrollY, width: r.width, height: r.height};
}
function unionRect(el) {
  let boxes = [rectOf(el)];
  for (const child of el.querySelectorAll('img,picture,h1,h2,span,div')) {
    const r = rectOf(child);
    if (r.width > 1 && r.height > 1) boxes.push(r);
  }
  boxes = boxes.filter(r => r.width > 0 && r.height > 0);
  if (!boxes.length) return {x: 0, y: 0, width: 0, height: 0};
  const x1 = Math.min(...boxes.map(r => r.x));
  const y1 = Math.min(...boxes.map(r => r.y));
  const x2 = Math.max(...boxes.map(r => r.x + r.width));
  const y2 = Math.max(...boxes.map(r => r.y + r.height));
  return {x: x1, y: y1, width: x2 - x1, height: y2 - y1};
}
function visible(el) {
  const style = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== 'none' && style.visibility !== 'hidden' && r.width > 1 && r.height > 1;
}
function clean(text) {
  return (text || '').trim().replace(/\s+/g, ' ');
}
const hero = [];
const slider = document.querySelector('.widget-banner-slider.home-banner') || document.querySelector('.widget-banner-slider');
if (slider) {
  const sliderRect = rectOf(slider);
  [...slider.querySelectorAll('.owl-item:not(.cloned)')].forEach((item, domIndex) => {
    const link = item.querySelector('a[href]');
    if (!link) return;
    const img = item.querySelector('img');
    const itemRect = rectOf(item);
    hero.push({
      surface: 'homepage_hero',
      dom_index: domIndex,
      name: clean((img && img.alt) || link.getAttribute('title') || link.innerText || link.textContent),
      url: link.href,
      slot: `slide_${domIndex + 1}`,
      active: item.classList.contains('active'),
      screenshot_region: (itemRect.width > 1 && itemRect.height > 1) ? itemRect : sliderRect
    });
  });
}
const tiles = [];
const anchors = [...document.querySelectorAll('a[data-banner-medium], a[href*="banner_medium=dt-hpcategory"], a[href*="banner_medium=m-hpcategory"]')];
anchors.forEach((a, domIndex) => {
  if (!visible(a)) return;
  const zone = a.closest('[data-zone]');
  const medium = a.getAttribute('data-banner-medium') || new URL(a.href).searchParams.get('banner_medium') || '';
  if (!['hptile', 'dt-hp-half', 'dt-redbar', 'dt-hpcategory', 'm-hpcategory'].includes(medium)) return;
  let companionText = '';
  if (zone) {
    for (const other of zone.querySelectorAll('a[href]')) {
      if (other.href === a.href && clean(other.innerText || other.textContent)) {
        companionText = clean(other.innerText || other.textContent);
        break;
      }
    }
  }
  const img = a.querySelector('img');
  tiles.push({
    surface: 'homepage_tile',
    dom_index: domIndex,
    name: companionText || clean(a.innerText || a.textContent) || clean(a.getAttribute('title')) || clean(img && img.alt),
    alt: clean(img && img.alt),
    title: clean(a.getAttribute('title')),
    url: a.href,
    slot: (zone && zone.getAttribute('data-zone')) || a.getAttribute('data-banner-id') || '',
    banner_medium: medium,
    banner_campaign: a.getAttribute('data-banner-campaign') || new URL(a.href).searchParams.get('banner_campaign') || '',
    banner_id: a.getAttribute('data-banner-id') || new URL(a.href).searchParams.get('banner_id') || '',
    screenshot_region: unionRect(a)
  });
});
return {hero, tiles};
}'''


def extract_promotions_page_placements(page: Any) -> list[dict[str, Any]]:
    raw = page.evaluate(PROMOTIONS_PAGE_SCRIPT)
    return prepare_surface_placements(raw, 'promotions_page', page.url)


def extract_homepage_placements(page: Any) -> list[dict[str, Any]]:
    raw = page.evaluate(HOMEPAGE_SCRIPT)
    hero = prepare_surface_placements(raw.get('hero') or [], 'homepage_hero', page.url)
    tiles = prepare_surface_placements(raw.get('tiles') or [], 'homepage_tile', page.url)
    return hero + tiles


def write_placement_artifact(path: Path, page_url: str, placements: list[dict[str, Any]], errors: list[str] | None = None) -> None:
    payload = {
        'page_url': page_url,
        'captured_at': utc_now(),
        'placements': placements,
        'errors': errors or [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def load_placement_artifact(html_path: Path) -> list[dict[str, Any]]:
    path = placement_artifact_path(html_path)
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return []
    return payload.get('placements') or []


def homepage_promotion_rows(placements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for item in placements:
        if item.get('surface') not in {'homepage_hero', 'homepage_tile'}:
            continue
        name = (item.get('name') or item.get('title') or item.get('alt') or item.get('url') or '').strip()
        if not name or not item.get('url'):
            continue
        rows.append({
            'product_name': name[:500],
            'brand': None,
            'barcode': None,
            'product_url': item.get('url'),
            'regular_price': None,
            'sale_price': None,
            'discount_text': None,
            'discount_percent': None,
            'promo_text': ((item.get('title') or item.get('alt') or item.get('name') or '') + ' ' + ' '.join(x for x in (item.get('banner_medium'), item.get('banner_campaign'), item.get('banner_id')) if x)).strip()[:1000],
            'promo_label': None,
            'start_date': None,
            'end_date': None,
            'currency': 'NZD',
            'evidence_text': (
                f"Homepage surface {item.get('surface')} position {item.get('position_index')}; "
                f"target_type={item.get('target_type')}; target={item.get('url')}; "
                f"slot={item.get('slot') or 'unknown'}"
            ),
            'surface': item.get('surface'),
            'position_index': item.get('position_index'),
            'screenshot_region': item.get('screenshot_region'),
        })
    return rows


def capture_hero_slide_screenshots(page: Any, placements: list[dict[str, Any]], output_dir: Path, stem: str, max_slides: int = 12) -> list[str]:
    """Best-effort per-slide screenshots; slide link extraction does not depend on these."""
    errors: list[str] = []
    heroes = [item for item in placements if item.get('surface') == 'homepage_hero']
    if not heroes:
        return errors
    try:
        items = page.locator('.widget-banner-slider .owl-item:not(.cloned)')
        count = min(int(items.count()), len(heroes), max_slides)
    except Exception as exc:
        return [f'carousel_locator:{type(exc).__name__}:{str(exc)[:160]}']
    if count <= 0:
        return errors
    for index in range(count):
        item = items.nth(index)
        try:
            class_name = item.get_attribute('class') or ''
            if 'active' not in class_name and count > 1:
                previous_active = None
                for _ in range(count + 1):
                    class_name = item.get_attribute('class') or ''
                    if 'active' in class_name:
                        break
                    active_now = page.evaluate("""() => {
                        const el = document.querySelector('.widget-banner-slider .owl-item.active');
                        return el ? el.textContent.slice(0, 100) : '';
                    }""")
                    if previous_active == active_now:
                        break
                    previous_active = active_now
                    next_button = page.locator('.widget-banner-slider .owl-next').first
                    if not next_button.is_visible():
                        break
                    next_button.click(timeout=1500)
                    page.wait_for_timeout(450)
            class_name = item.get_attribute('class') or ''
            if 'active' not in class_name:
                continue
            path = output_dir / f'{stem}_hero_slide_{index + 1:02d}.png'
            item.screenshot(path=str(path), timeout=5000)
            heroes[index]['slide_screenshot_path'] = str(path)
        except Exception as exc:
            errors.append(f'hero_slide_{index + 1}:{type(exc).__name__}:{str(exc)[:160]}')
    return errors
