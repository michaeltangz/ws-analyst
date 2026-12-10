from __future__ import annotations

import base64
import io
import json
import re
import sqlite3
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from genai_prices import calc_price
from openai import OpenAI
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from pydantic_ai.usage import RequestUsage
from pydantic_ai import ImageUrl

from .agent_contracts import ExtractorInput
from .agent_runtime import run_structured_agent
from .db import insert_extraction_reject, insert_llm_call
from .placement import canonical_target_url, load_placement_artifact


class PromotionRecord(BaseModel):
    product_name: str
    brand: str | None = None
    barcode: str | None = None
    product_url: str | None = None
    regular_price: float | None = None
    sale_price: float | None = None
    discount_text: str | None = None
    discount_percent: float | None = None
    promo_text: str | None = None
    promo_label: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    promo_start: str | None = None
    promo_end: str | None = None
    currency: str | None = 'NZD'
    evidence_text: str
    source_page_url: str | None = None
    surface: str | None = None
    position_index: int | None = None
    screenshot_region: dict[str, Any] | None = None


class ServiceRecord(BaseModel):
    name: str
    service_type: str | None = None
    summary: str | None = None
    url: str | None = None
    price_text: str | None = None
    evidence_text: str


class ExtractionResult(BaseModel):
    retailer: str
    source_page_url: str
    promotions: list[PromotionRecord] = Field(default_factory=list)
    services: list[ServiceRecord] = Field(default_factory=list)
    extraction_notes: list[str] = Field(default_factory=list)


class VisibleHTMLParser(HTMLParser):
    BLOCK_TAGS = {'p', 'div', 'li', 'br', 'tr', 'h1', 'h2', 'h3', 'h4', 'section', 'article', 'aside', 'footer', 'header'}
    SKIP_TAGS = {'script', 'style', 'noscript', 'svg', 'template'}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.text_parts: list[str] = []
        self.anchor_stack: list[dict[str, Any]] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == 'a':
            href = dict(attrs).get('href') or ''
            self.anchor_stack.append({'href': href, 'parts': []})
        if tag in self.BLOCK_TAGS:
            self.text_parts.append('\n')

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag == 'a' and self.anchor_stack:
            item = self.anchor_stack.pop()
            text = ' '.join(''.join(item['parts']).split())
            if item['href'] and text:
                self.links.append({'text': text[:300], 'href': item['href']})
        if tag in self.BLOCK_TAGS:
            self.text_parts.append('\n')

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if data.strip():
            self.text_parts.append(data)
            for anchor in self.anchor_stack:
                anchor['parts'].append(data)


def compact_lines(text: str) -> str:
    lines = [' '.join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    deduped: list[str] = []
    previous = None
    for line in lines:
        if line != previous:
            deduped.append(line)
        previous = line
    return '\n'.join(deduped)


def extract_visible_text_and_links(html: str, base_url: str) -> tuple[str, list[dict[str, str]]]:
    parser = VisibleHTMLParser()
    parser.feed(html)
    text = compact_lines(''.join(parser.text_parts))
    links: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for link in parser.links:
        href = urllib.parse.urljoin(base_url, link['href'])
        key = (link['text'], href)
        if key in seen or len(link['text']) < 8 or href.endswith('#'):
            continue
        seen.add(key)
        links.append({'text': link['text'], 'url': href})
    return text, links


def extract_embedded_window_products(html: str, limit: int = 30) -> list[dict[str, Any]]:
    marker = re.search(r'window\.products\s*=\s*', html)
    if not marker:
        return []
    start = html.find('[', marker.end())
    if start < 0:
        return []
    try:
        value, _ = json.JSONDecoder().raw_decode(html[start:])
    except Exception:
        return []
    return value[:limit] if isinstance(value, list) else []


GST_ONLY_DISCOUNT_PCT = 100.0 * (1.0 - 1.0 / 1.15)  # 13.043478...%


def money_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(str(value).replace('$', '').replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def percent_discount(regular_price: float | None, sale_price: float | None) -> float | None:
    if regular_price is None or sale_price is None or regular_price <= 0:
        return None
    return (regular_price - sale_price) / regular_price * 100.0


def is_gst_representation(regular_price: float | None, sale_price: float | None, tolerance_pct: float = 0.5) -> bool:
    """True when two prices differ by the inc/ex-GST ratio, within tolerance.

    OfficeMax commonly renders one selling price as both inc GST and ex GST.
    That ratio is 13.043478%, not evidence of a promotional reduction.
    """
    pct = percent_discount(regular_price, sale_price)
    return pct is not None and abs(pct - GST_ONLY_DISCOUNT_PCT) <= tolerance_pct


def close_money(a: float | None, b: float | None, tolerance: float = 0.011) -> bool:
    return a is not None and b is not None and abs(a - b) <= tolerance


def canonical_ribbon_label(src: str) -> str | None:
    filename = urllib.parse.unquote(urllib.parse.urlsplit(src).path.rsplit('/', 1)[-1])
    stem = filename.rsplit('.', 1)[0]
    stem = re.sub(r'-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$', '', stem)
    key = re.sub(r'[-_\s]+', '', stem).lower()
    if key.startswith('hotprice'): return 'HOT PRICE'
    if key.startswith('multibuyoffer'): return 'MULTI-BUY OFFER'
    if key.startswith('freebie'): return 'FREEBIE'
    if key.startswith('clearance'): return 'CLEARANCE'
    if key.startswith('promo'): return 'PROMO'
    save = re.fullmatch(r'save(\d+)', key)
    if save: return f'SAVE {save.group(1)}%'
    label = re.sub(r'[-_]+', ' ', stem).strip()
    label = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', label)
    return label.upper() or None


def quantity_breaks_from_block(block: str) -> list[dict[str, Any]]:
    match = re.search(r'data-quantity-breaks="([^"]+)"', block, re.I | re.S)
    if not match:
        return []
    import html as html_module, json
    try:
        rows = json.loads(html_module.unescape(match.group(1)))
    except Exception:
        return []
    return [x for x in rows if isinstance(x, dict) and x.get('BreakRange')]


def quantity_break_text(breaks: list[dict[str, Any]]) -> str | None:
    if len(breaks) < 2:
        return None
    rows=[]
    for row in breaks[1:]:
        inc=row.get('NettPriceInc'); ex=row.get('NettPriceEx'); br=row.get('BreakRange')
        if br and inc is not None and ex is not None:
            rows.append(f"{br} ${float(inc):.2f} inc GST / ${float(ex):.2f} ex GST each")
    return 'Multi Buy ' + '; '.join(rows) if rows else None


def promo_ribbon_labels(html: str) -> list[str]:
    """Extract genuine primary-product ribbon labels from saved OfficeMax HTML."""
    labels: list[str] = []
    scope_match = re.search(r'<aside class=["\']product-ribbons["\']>(.*?)</aside>', html, re.I | re.S)
    scope = scope_match.group(1) if scope_match else html
    for src in re.findall(r'<img[^>]+class=["\'][^"\']*product-ribbon-img[^"\']*["\'][^>]+src=["\']([^"\']+)["\']', scope, re.I):
        filename = urllib.parse.unquote(urllib.parse.urlsplit(src).path.rsplit('/', 1)[-1])
        stem = filename.rsplit('.', 1)[0]
        label = canonical_ribbon_label(src)
        if label and label not in labels:
            labels.append(label)
    return labels


def html_has_was_price_evidence(html: str) -> bool:
    """Detect explicit was/now evidence rather than GST-inclusive/exclusive pairs."""
    if re.search(r'<(?:s|del)\b', html, re.I) or 'line-through' in html.lower():
        return True
    if re.search(r'(?:was-price|price-was|wasprice|rrp-price)', html, re.I):
        return True
    without_scripts = re.sub(r'<script\b.*?</script>', ' ', html, flags=re.I | re.S)
    visible = re.sub(r'<[^>]+>', ' ', without_scripts)
    visible = ' '.join(visible.split())
    return bool(re.search(r'\b(?:was|rrp)\b\s*[:\-]?\s*\$\s*\d', visible, re.I))


def matching_embedded_product(product_name: str, embedded: list[dict[str, Any]]) -> dict[str, Any] | None:
    wanted = normalize_name_for_price_match(product_name)
    for row in embedded:
        if normalize_name_for_price_match(str(row.get('Description') or row.get('name') or '')) == wanted:
            return row
    return None


def normalize_name_for_price_match(value: str) -> str:
    return re.sub(r'\s+', ' ', (value or '').strip().lower())


def normalize_promotion_price_record(item: PromotionRecord, embedded: list[dict[str, Any]], html: str) -> dict[str, Any]:
    """Normalize one extracted promotion to inc-GST and remove GST-ratio artefacts.

    Returns audit metadata. A regular/sale pair within 0.5 percentage points of
    the GST-only ratio is treated as a tax-display artifact unless explicit
    was/now evidence exists in the HTML.
    """
    row = matching_embedded_product(item.product_name, embedded)
    inc = money_number(row.get('PriceForOneInc')) if row else None
    ex = money_number(row.get('PriceForOneEx')) if row else None
    explicit_was = html_has_was_price_evidence(html)
    original = {'regular_price': item.regular_price, 'sale_price': item.sale_price, 'discount_percent': item.discount_percent}
    artifact = is_gst_representation(item.regular_price, item.sale_price)
    used_embedded = False

    if inc is not None and ex is not None:
        sale_matches_ex = close_money(item.sale_price, ex)
        regular_matches_ex = close_money(item.regular_price, ex)
        regular_matches_inc = close_money(item.regular_price, inc)
        # Embedded PriceForOneInc is the authoritative tax-inclusive selling price.
        item.sale_price = inc
        used_embedded = True
        if artifact or regular_matches_inc or regular_matches_ex:
            if explicit_was:
                # Keep a genuine was price, converting it when the source display was ex-GST.
                if item.regular_price is not None and sale_matches_ex and not regular_matches_inc:
                    item.regular_price = round(item.regular_price * 1.15, 2)
                pct = percent_discount(item.regular_price, item.sale_price)
                item.discount_percent = round(pct, 2) if pct is not None else None
            else:
                item.regular_price = None
                item.discount_percent = None
                if item.discount_text and re.search(r'\d+(?:\.\d+)?\s*%', item.discount_text):
                    item.discount_text = None
        elif item.regular_price is not None and item.sale_price is not None:
            # Conservative fallback: do not infer a discount merely because a promo ribbon exists.
            if explicit_was:
                if sale_matches_ex:
                    item.regular_price = round(item.regular_price * 1.15, 2)
                pct = percent_discount(item.regular_price, item.sale_price)
                item.discount_percent = round(pct, 2) if pct is not None else None
            else:
                item.regular_price = None
                item.discount_percent = None
    elif artifact and not explicit_was:
        # Without embedded confirmation, the larger value in a GST-ratio pair is normally inc GST.
        item.sale_price = max(float(item.regular_price), float(item.sale_price))
        item.regular_price = None
        item.discount_percent = None

    labels = promo_ribbon_labels(html)
    if labels:
        label_text = ', '.join(labels)
        item.promo_label = label_text
        if not item.promo_text or item.promo_text.strip().lower() in {'promotion', 'promo', 'hot price'}:
            item.promo_text = label_text
    return {
        'original': original,
        'normalized': {'regular_price': item.regular_price, 'sale_price': item.sale_price, 'discount_percent': item.discount_percent},
        'gst_ratio_artifact': artifact,
        'explicit_was_price_evidence': explicit_was,
        'promo_labels': labels,
        'promo_label': item.promo_label,
        'used_embedded_price': used_embedded,
    }


def product_page_promotion_details(html: str) -> dict[str, Any]:
    """Extract exact promotional-offer wording and dates from a saved OfficeMax product page."""
    import html as html_lib
    from datetime import datetime as _dt

    def text_of(fragment: str) -> str:
        fragment = re.sub(r'<script\b.*?</script>', ' ', fragment or '', flags=re.I | re.S)
        fragment = re.sub(r'<[^>]+>', ' ', fragment)
        return re.sub(r'\s+', ' ', html_lib.unescape(fragment)).strip()

    box_match = re.search(r'<div\b[^>]*class=["\'][^"\']*widget-promotional-description-box[^"\']*["\'][^>]*>(.*?)(?:<div class="custom-widget-wrapper"|</body>)', html or '', re.I | re.S)
    if not box_match:
        return {'offer_text': None, 'start_date': None, 'end_date': None}
    box = box_match.group(1)
    offer_match = re.search(r'<div\b[^>]*class=["\'][^"\']*addReadMore[^"\']*["\'][^>]*>(.*?)</div>\s*</div>\s*<div\b[^>]*promotion-period', box, re.I | re.S)
    offer = text_of(offer_match.group(1)) if offer_match else ''
    period_match = re.search(r'<div\b[^>]*class=["\'][^"\']*promotional-description-box-promotion-period[^"\']*["\'][^>]*>(.*?)</div>', box, re.I | re.S)
    period = text_of(period_match.group(1)) if period_match else ''
    start_date = end_date = None
    match = re.search(r'Promotion\s+Dates\s*:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})\s+to\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})', period, re.I)
    if match:
        parsed = []
        for value in match.groups():
            try:
                parsed.append(_dt.strptime(value, '%d %B %Y').date().isoformat())
            except ValueError:
                parsed.append(None)
        start_date, end_date = parsed
    return {'offer_text': offer or None, 'start_date': start_date, 'end_date': end_date}

def freebie_script_details(html: str) -> dict[str, Any]:
    """Extract the global free-gift script details when present in saved OfficeMax HTML."""
    targets_match = re.search(r'var\s+TARGET_PRODUCTS\s*=\s*\[(.*?)\]', html or '', re.I | re.S)
    targets = re.findall(r'["\'](\d{5,})["\']', targets_match.group(1)) if targets_match else []
    end_match = re.search(r'END_DATE\s*=\s*new\s+Date\(["\'](\d{4}-\d{2}-\d{2})', html or '', re.I)
    return {'target_codes': targets, 'end_date': end_match.group(1) if end_match else None, 'offer_text': 'Free gift'}


def apply_card_quantity_breaks(result: ExtractionResult, html: str) -> None:
    """Populate multi-buy mechanics from saved OfficeMax product-card data.

    These are quantity promotions, never was/now prices.
    """
    freebie=freebie_script_details(html)
    starts=list(re.finditer(r'<div\b(?=[^>]*\bclass=["\'][^"\']*\bproduct\b)(?=[^>]*\bdata-role=["\']product["\'])[^>]*>',html or '',re.I))
    blocks=[]
    for i,m in enumerate(starts):
        blocks.append(html[m.start():(starts[i+1].start() if i+1<len(starts) else len(html))])
    for item in result.promotions:
        code_match=re.search(r'-(\d{5,})(?:\.html?)?/?$',item.product_url or '')
        if not code_match:
            continue
        code=code_match.group(1)
        block=next((b for b in blocks if f'data-product-code="{code}"' in b[:2000]), '')
        if not block:
            continue
        text=quantity_break_text(quantity_breaks_from_block(block))
        if text and not item.discount_text:
            item.discount_text=text
            if item.promo_text and item.promo_text.strip().upper() in {'PROMO','HOT PRICE','MULTI-BUY OFFER','FREEBIE','CLEARANCE'}:
                item.promo_text=text
        if (item.promo_label or '').upper() == 'FREEBIE' and (not item.promo_text or item.promo_text.strip().upper() == 'FREEBIE'):
            item.promo_text = freebie['offer_text']
        if code in freebie['target_codes'] and freebie['end_date'] and not item.end_date:
            item.end_date = freebie['end_date']
            item.promo_end = freebie['end_date']


def product_link_priority(link: dict[str, str]) -> int:
    path = urllib.parse.urlsplit(link['url']).path.lower()
    score = 0
    if re.search(r'-\d{5,}(?:\.html?)?/?$', path):
        score += 3
    if '/p/' in path or '/product' in path:
        score += 2
    if re.search(r'\d{5,}', path):
        score += 1
    if len(link.get('text', '')) >= 20:
        score += 1
    return score


def fill_missing_product_urls(result: ExtractionResult, links: list[dict[str, str]], source_url: str) -> None:
    def simplify(value: str) -> str:
        return ' '.join((value or '').lower().split())

    product_links = [link for link in links if product_link_priority(link) > 0]
    for item in result.promotions:
        if item.product_url:
            continue
        wanted = simplify(item.product_name)
        best_url = None
        best_score = 0.0
        for link in product_links:
            candidate = simplify(link.get('text', ''))
            if not candidate:
                continue
            if candidate == wanted:
                score = 1.0
            elif wanted in candidate or candidate in wanted:
                import difflib
                score = 0.9 + 0.1 * difflib.SequenceMatcher(None, wanted, candidate).ratio()
            else:
                import difflib
                score = difflib.SequenceMatcher(None, wanted, candidate).ratio()
            if score > best_score:
                best_score = score
                best_url = link['url']
        if best_url and best_score >= 0.86:
            item.product_url = normalize_product_url(best_url, source_url)


def normalize_product_url(url: str | None, base_url: str) -> str | None:
    if not url:
        return None
    absolute = urllib.parse.urljoin(base_url, url.strip())
    parts = urllib.parse.urlsplit(absolute)
    if parts.scheme not in ('http', 'https'):
        return None
    base_host = urllib.parse.urlsplit(base_url).netloc.lower().removeprefix('www.')
    host = parts.netloc.lower().removeprefix('www.')
    if host != base_host:
        return None
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    drop = {'searchid', 'searchpos', 'utm_source', 'utm_medium', 'utm_campaign', 'campaigncode'}
    kept = [(k, v) for k, v in query if k.lower() not in drop]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or '/', urllib.parse.urlencode(kept), ''))


def screenshot_as_jpeg_data_url(path: Path, max_height: int) -> str:
    image = Image.open(path).convert('RGB')
    if image.height > max_height:
        width = max(1, round(image.width * max_height / image.height))
        image = image.resize((width, max_height))
    quality = 86
    for _ in range(5):
        buf = io.BytesIO()
        image.save(buf, format='JPEG', quality=quality, optimize=True)
        data = buf.getvalue()
        if len(data) <= 3_500_000:
            break
        quality = max(55, quality - 10)
        image = image.resize((max(640, int(image.width * 0.85)), max(800, int(image.height * 0.85))))
    return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii')


def extraction_prompt(retailer: str, source_url: str, page_text: str, links_text: str, embedded_text: str, max_products: int, retry_error: str | None) -> str:
    retry = f'\nThe previous response failed validation with this error. Correct it and return only valid JSON:\n{retry_error}\n' if retry_error else ''
    return f'''Extract promotion and service records from this saved retailer page.

Retailer: {retailer}
Source page URL: {source_url}

Rules:
- Return only JSON matching the response schema.
- One promotion record per distinct promoted product, capped at {max_products}.
- Do not invent missing values; use null.
- Prices are numeric dollar values when visible; do not include currency symbols in numeric fields. Do not mistake inc-GST and ex-GST representations of the same selling price for regular versus sale prices. If embedded data contains PriceForOneInc and PriceForOneEx, those are tax representations of one selling price, not a discount. If only one selling price is shown, put it in sale_price and leave regular_price null.
- Record regular_price and discount_percent only for a genuine was/now price or explicit percentage promotion. A promotional ribbon alone is evidence of a pushed item but is not enough to infer a percentage discount. Copy visible ribbon text into promo_label when shown.
- discount_percent is numeric without the percent sign when explicitly shown or directly computable from regular/sale prices.
- product_url must be copied from the supplied links when a matching product link is available; do not invent URLs.
- evidence_text must quote or closely summarize the exact page evidence for the record.
- Services means actual services mentioned on the page (for example printing, delivery, business services). Do not turn ordinary products into services.
- Use ISO dates only when explicit/unambiguous; otherwise null.
- If fewer than {max_products} promotions are visible, return only those visible.
{retry}

VISIBLE PAGE TEXT:
{page_text}

PRODUCT/CANDIDATE LINKS:
{links_text}

EMBEDDED PRODUCT DATA IF PRESENT:
{embedded_text}
'''


def response_text(response: Any) -> str:
    content = response.choices[0].message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(part.get('text', '') if isinstance(part, dict) else getattr(part, 'text', '') for part in content)
    return str(content or '')


def usage_and_price(response: Any, model: str) -> tuple[dict[str, int], float | None]:
    usage = getattr(response, 'usage', None)
    input_tokens = int(getattr(usage, 'prompt_tokens', 0) or 0)
    output_tokens = int(getattr(usage, 'completion_tokens', 0) or 0)
    cache_read = 0
    cache_write = 0
    details = getattr(usage, 'prompt_tokens_details', None)
    if details is not None:
        cache_read = int(getattr(details, 'cached_tokens', 0) or 0)
        cache_write = int(getattr(details, 'cache_write_tokens', 0) or 0)
    reasoning = 0
    completion_details = getattr(usage, 'completion_tokens_details', None)
    if completion_details is not None:
        reasoning = int(getattr(completion_details, 'reasoning_tokens', 0) or 0)
    extra = getattr(usage, 'model_extra', {}) or {}
    if not reasoning and isinstance(extra, dict):
        completion_extra = extra.get('completion_tokens_details') or {}
        if isinstance(completion_extra, dict):
            reasoning = int(completion_extra.get('reasoning_tokens') or 0)
    cost = getattr(usage, 'cost', None)
    if cost is None:
        cost = extra.get('cost') if isinstance(extra, dict) else None
    if cost is None:
        try:
            request_usage = RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=cache_read)
            cost = float(calc_price(request_usage, model_ref=model, provider_id='openrouter').total_price)
        except Exception:
            cost = None
    return {'input': input_tokens, 'output': output_tokens, 'cache_read': cache_read, 'cache_write': cache_write, 'reasoning': reasoning, 'requests': 1}, cost


def parse_model_json(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith('```'):
        stripped = re.sub(r'^```(?:json)?\s*', '', stripped)
        stripped = re.sub(r'\s*```$', '', stripped)
    return json.loads(stripped)


def apply_promotion_placements(result: ExtractionResult, placements: list[dict[str, Any]], source_url: str) -> None:
    def simplify(value: str | None) -> str:
        return ' '.join((value or '').lower().split())

    def url_key(value: str | None) -> str | None:
        return canonical_target_url(value, source_url)

    def code_from_url(value: str | None) -> str | None:
        if not value:
            return None
        match = re.search(r'-(\d{5,})(?:\.html?)?/?$', urllib.parse.urlsplit(value).path)
        return match.group(1) if match else None

    page_placements = [item for item in placements if item.get('surface') == 'promotions_page']
    by_url = {url_key(item.get('url')): item for item in page_placements if url_key(item.get('url'))}
    by_code = {str(item.get('product_code')): item for item in page_placements if item.get('product_code')}
    by_name = {simplify(item.get('name')): item for item in page_placements if item.get('name')}
    for item in result.promotions:
        placement = by_url.get(url_key(item.product_url))
        if placement is None:
            code = code_from_url(item.product_url)
            placement = by_code.get(code or '')
        if placement is None:
            placement = by_name.get(simplify(item.product_name))
        if placement is None:
            continue
        item.surface = 'promotions_page'
        item.position_index = placement.get('position_index')
        item.screenshot_region = placement.get('screenshot_region')


def extract_page_promotions(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    retailer_name: str,
    source_url: str,
    html_path: Path,
    screenshot_path: Path,
    env: dict[str, str],
    config: dict[str, Any],
    data_dir: Path,
) -> tuple[ExtractionResult | None, str | None]:
    ext = config['extraction']
    max_products = int(ext['max_products'])
    html = html_path.read_text(encoding='utf-8', errors='replace')
    page_text, links = extract_visible_text_and_links(html, source_url)
    embedded = extract_embedded_window_products(html, max_products)
    page_text = page_text[: int(ext['page_text_chars'])]
    links = sorted(links, key=product_link_priority, reverse=True)
    links_text = json.dumps(links[:180], ensure_ascii=False)[: int(ext['anchor_text_chars'])]
    embedded_text = json.dumps(embedded, ensure_ascii=False)[:12000]
    image_url = screenshot_as_jpeg_data_url(screenshot_path, int(ext['image_max_height']))
    artifact_root = data_dir / 'agent_runs' / f'run_{run_id}' / 'extractor'
    raw_dir = data_dir / 'llm_raw' / f'run_{run_id}'
    raw_dir.mkdir(parents=True, exist_ok=True)
    retry_error = None
    last_error = None
    for attempt in (1, 2):
        prompt = extraction_prompt(retailer_name, source_url, page_text, links_text, embedded_text, max_products, retry_error)
        extractor_input = ExtractorInput(
            run_id=run_id,
            retailer_name=retailer_name,
            source_url=source_url,
            page_text=page_text,
            links_text=links_text,
            embedded_text=embedded_text,
            retry_error=retry_error,
        )
        try:
            result, _usage, _cost, _input_ref, _output_ref = run_structured_agent(
                con,
                run_id=run_id,
                agent_name='extractor',
                step_key=f'promotions_attempt_{attempt}',
                purpose=f'extraction:attempt_{attempt}',
                input_model=extractor_input,
                input_payload=extractor_input.model_dump(mode='json'),
                output_type=ExtractionResult,
                system_prompt='You extract structured retailer promotion data accurately. Return only the structured output requested.',
                user_prompt=[prompt, ImageUrl(image_url)],
                model_settings={
                    'max_tokens': int(ext['max_tokens']),
                    'temperature': 0.1,
                    'openai_reasoning_effort': ext.get('reasoning_effort', 'none'),
                    'extra_body': {'usage': {'include': True}},
                },
                env=env,
                artifact_root=artifact_root,
                timeout=180,
                attempt=attempt,
            )
            result.promotions = result.promotions[:max_products]
            fill_missing_product_urls(result, links, source_url)
            for item in result.promotions:
                item.source_page_url = source_url
                item.product_url = normalize_product_url(item.product_url, source_url)
                normalize_promotion_price_record(item, embedded, html)
            apply_promotion_placements(result, load_placement_artifact(html_path), source_url)
            for service in result.services:
                service.url = normalize_product_url(service.url, source_url)
            raw_path = raw_dir / f'extraction_attempt_{attempt}.txt'
            raw_path.write_text(json.dumps(result.model_dump(mode='json'), ensure_ascii=False), encoding='utf-8')
            return result, None
        except Exception as e:
            retry_error = str(e)[:1500]
            last_error = f'model_or_validation:{type(e).__name__}:{str(e)[:500]}'
            insert_extraction_reject(con, run_id, retailer_id, source_url, f'extraction_attempt_{attempt}', str(e)[:2000])
    return None, last_error
