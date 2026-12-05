from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from .db import insert_extraction_reject
from .agent_contracts import MatcherInput
from .agent_runtime import run_structured_agent
from .matching import parse_quantity, unit_price
from .ontology import classify_product


class KeyDifferences(BaseModel):
    size: str | None = None
    material: str | None = None
    pack: str | None = None
    other: str | None = None


class JudgeResult(BaseModel):
    best_candidate_id: int | None
    is_equivalent: bool
    product_type: str = Field(max_length=100)
    key_differences: KeyDifferences
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(max_length=1200)


def quantity_payload(name: str | None, price: float | None) -> dict[str, Any]:
    quantity = parse_quantity(name)
    unit, unit_type = unit_price(price, name)
    return {
        'quantity': {'value': quantity[0], 'unit': quantity[1]} if quantity else None,
        'unit_price': unit,
        'unit_price_unit': unit_type,
    }


def candidate_payload(row: sqlite3.Row, evidence_chars: int) -> dict[str, Any]:
    price = float(row['price']) if row['price'] is not None else None
    quantity = quantity_payload(row['name'], price)
    evidence = (row['evidence_text'] or row['name'] or '')[:evidence_chars]
    return {
        'candidate_id': int(row['id']),
        'name': row['name'],
        'brand': row['brand'],
        'source': row['source'],
        'source_date': row['source_date'],
        'price_incl_gst': price,
        'price_confidence': row['price_confidence'] if 'price_confidence' in row.keys() else None,
        'parsed_quantity': quantity['quantity'],
        'unit_price': quantity['unit_price'],
        'unit_price_unit': quantity['unit_price_unit'],
        'url': row['product_url'],
        'snippet_evidence': evidence,
    }


def competitor_payload(row: sqlite3.Row) -> dict[str, Any]:
    price = float(row['price']) if row['price'] is not None else None
    quantity = quantity_payload(row['name'], price)
    return {
        'name': row['name'],
        'brand': row['brand'],
        'sku': row['sku'],
        'mpn': row['mpn'],
        'price_incl_gst': price,
        'parsed_quantity': quantity['quantity'],
        'unit_price': quantity['unit_price'],
        'unit_price_unit': quantity['unit_price_unit'],
    }


def judge_prompt(competitor: dict[str, Any], candidates: list[dict[str, Any]], retry_error: str | None) -> str:
    retry = f'\nThe previous response failed validation. Correct it and return only valid JSON. Error:\n{retry_error}\n' if retry_error else ''
    return f'''You are judging whether Warehouse Stationery candidates are equivalent products to an OfficeMax promoted product.

Return only JSON matching the schema.

Critical rules:
- Choose best_candidate_id only when that candidate is the same kind of product and a plausible equivalent.
- Any Warehouse Stationery brand is acceptable, including house brands and third-party brands.
- Do not require the brands to match for equivalent products.
- Consider product type first, then key dimensions/size, material, format, colour where relevant, and pack quantity.
- Use the supplied ontology_attributes as authoritative normalized evidence when they conflict with noisy raw wording. Exact-required differences in size class, dimensions, gsm, paper size, tape colour/format, memo-cube form, or explicit colour scheme mean the candidate is not equivalent.
- For whiteboards, an explicitly different surface material is a reviewable alternative rather than an equivalent product; return best_candidate_id=null for it. An unspecified surface is unknown evidence, not a confirmed mismatch: if the other key attributes match, you may select the candidate and must note the unknown surface.
- For wall-mounted whiteboards, reversed dimension order such as 600 x 900mm versus 900 x 600mm is the same physical size unless the product explicitly requires a portrait or landscape orientation.
- Pack-size differences do not automatically prevent equivalence; note them in key_differences.pack.
- Accessory and format differences matter for price comparison. If the candidate bundles a meaningful extra item or component (for example a dispenser, holder, kit, or mobile stand), treat it as not equivalent and return best_candidate_id=null, even if the underlying product is otherwise similar. Ordinary included components do not count as meaningful extras.
- If the candidate is a different core format or configuration (for example mobile versus wall-mounted, holder versus refill, kit versus single replacement item, or materially different construction), return best_candidate_id=null instead of selecting it.
- If no candidate is the same kind of product, return best_candidate_id=null and is_equivalent=false.
- Never choose the "least wrong" candidate.
- confidence is the equivalence confidence when a candidate is selected. If returning null, confidence is your confidence in the rejection.
- Include every schema field in every response; use null inside key_differences when a difference is unknown.
- Keep reason short and specific.
- candidate_id values are internal identifiers for best_candidate_id only. Never mention numeric candidate identifiers in reason or key_differences; refer to products by short descriptive names instead.
{retry}

OFFICEMAX PRODUCT:
{json.dumps(competitor, ensure_ascii=False, indent=2)}

WAREHOUSE STATIONERY CANDIDATES:
{json.dumps(candidates, ensure_ascii=False, indent=2)}
'''


INTERNAL_CANDIDATE_REFERENCE_RE = re.compile(r'\bcandidate(?:[_\s]+id)?\s*#?\s*\d+\b', re.I)


def contains_internal_candidate_reference(result: JudgeResult) -> bool:
    text = ' '.join(
        value for value in [
            result.reason,
            result.key_differences.size,
            result.key_differences.material,
            result.key_differences.pack,
            result.key_differences.other,
        ] if value
    )
    return bool(INTERNAL_CANDIDATE_REFERENCE_RE.search(text))


def validate_judge_result(data: dict[str, Any], candidate_ids: set[int]) -> JudgeResult:
    result = JudgeResult.model_validate(data)
    if result.best_candidate_id is None and result.is_equivalent:
        raise ValueError('best_candidate_id null requires is_equivalent=false')
    if result.best_candidate_id is not None and not result.is_equivalent:
        raise ValueError('selected candidate requires is_equivalent=true')
    if result.best_candidate_id is not None and result.best_candidate_id not in candidate_ids:
        raise ValueError('best_candidate_id is not one of the supplied candidate ids')
    result = ensure_accessory_difference_recorded(result)
    if contains_internal_candidate_reference(result):
        raise ValueError('reason/key_differences must not mention internal numeric candidate identifiers')
    return result


ACCESSORY_WORDS = r'(?:mobile\s+stand|pen\s+shelf|penshelf|pen\s+tray|dispenser|holder|kit|stand|tray)'
NEGATIVE_ACCESSORY_RE = re.compile(
    r'\b(?:no|without|lacks?|does\s+not\s+include|doesn\'t\s+include|not\s+include|not\s+bundled\s+with|same\s+as\s+(?:a\s+)?plain\s+roll)\b',
    re.I,
)
POSITIVE_ACCESSORY_PATTERNS = [
    rf'\b(?:candidate|ws|warehouse\s+stationery)\b.*\b(?:includes?|included|including|comes\s+with|bundled\s+with|has|with|on)\s+(?:a\s+|an\s+)?(?:\w+[\s-]+){{0,2}}?{ACCESSORY_WORDS}\b',
    rf'\b{ACCESSORY_WORDS}\s+(?:is\s+)?(?:included|inclusion|bundled)\b',
    rf'\bcandidate\s+is\b.*\b(?:on|with)\s+(?:a\s+|an\s+)?(?:\w+[\s-]+){{0,2}}?{ACCESSORY_WORDS}\b',
]


def strip_standard_features(sentence: str, standard_features: list[str] | None = None) -> str:
    stripped = sentence
    for feature in standard_features or []:
        stripped = re.sub(re.escape(feature), ' ', stripped, flags=re.I)
    return re.sub(r'\s+', ' ', stripped).strip()


def accessory_inclusion_sentence(text: str | None, standard_features: list[str] | None = None) -> str | None:
    """Return a sentence affirming inclusion of a separately usable accessory.

    Standard components that normally come with the product are stripped before
    detection. Negative or neutral statements do not count as inclusion.
    """
    for sentence in re.split(r'(?:\.(?=\s|$)|;|\n)+', text or ''):
        sentence = sentence.strip()
        accessory_text = strip_standard_features(sentence, standard_features)
        if not accessory_text or not re.search(ACCESSORY_WORDS, accessory_text, re.I):
            continue
        if NEGATIVE_ACCESSORY_RE.search(sentence):
            continue
        if any(re.search(pattern, accessory_text, re.I) for pattern in POSITIVE_ACCESSORY_PATTERNS):
            return sentence[:300]
    return None


def key_differences_text(result: JudgeResult) -> str:
    return '. '.join(
        value for value in [
            result.key_differences.size,
            result.key_differences.material,
            result.key_differences.pack,
            result.key_differences.other,
        ] if value
    )


def ensure_accessory_difference_recorded(result: JudgeResult) -> JudgeResult:
    """Copy the judge's own accessory-inclusion wording into key_differences when omitted.

    The model sometimes states the inclusion accurately in reason but leaves all
    key_differences fields null. This normalization preserves that evidence in the
    required structured field instead of discarding an otherwise valid judgment.
    """
    reason_hit = accessory_inclusion_sentence(result.reason)
    if reason_hit and not accessory_inclusion_sentence(key_differences_text(result)):
        if result.key_differences.other:
            result.key_differences.other = result.key_differences.other + '; ' + reason_hit
        else:
            result.key_differences.other = reason_hit
    return result


def accessory_guardrail_reason(result: JudgeResult, standard_features: list[str] | None = None) -> str | None:
    combined = '. '.join(value for value in [key_differences_text(result), result.reason] if value)
    return accessory_inclusion_sentence(combined, standard_features)


def judge_candidates(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    comp: sqlite3.Row,
    candidate_rows: list[sqlite3.Row],
    env: dict[str, str],
    config: dict[str, Any],
    data_dir: Path,
    catalog_names: list[str] | None = None,
) -> dict[str, Any]:
    judge_cfg = config.get('llm_judge', {})
    evidence_chars = int(judge_cfg.get('evidence_chars', 900))
    competitors = competitor_payload(comp)
    candidates = [candidate_payload(row, evidence_chars) for row in candidate_rows]
    catalog_names = list(dict.fromkeys([comp['name']] + (catalog_names or [row['name'] for row in candidate_rows])))
    competitors['ontology_attributes'] = classify_product(comp['name'], catalog_names).model_dump(mode='json')
    for payload, row in zip(candidates, candidate_rows):
        payload['ontology_attributes'] = classify_product(row['name'], catalog_names).model_dump(mode='json')
    candidate_ids = {int(row['id']) for row in candidate_rows}
    raw_dir = data_dir / 'llm_raw' / f'run_{run_id}'
    raw_dir.mkdir(parents=True, exist_ok=True)
    artifact_root = data_dir / 'agent_runs' / f'run_{run_id}' / 'matcher'
    retry_error = None
    last_error = None
    for attempt in (1, 2):
        prompt = judge_prompt(competitors, candidates, retry_error)
        matcher_input = MatcherInput(run_id=run_id, competitor=competitors, candidates=candidates, retry_error=retry_error)
        raw_path = raw_dir / f'judge_product_{int(comp["id"])}_attempt_{attempt}.txt'
        try:
            output, _usage, _cost, _input_ref, _output_ref = run_structured_agent(
                con,
                run_id=run_id,
                agent_name='matcher',
                step_key=f'product_{int(comp["id"])}_attempt_{attempt}',
                purpose=f'llm_judge:product_{int(comp["id"])}:attempt_{attempt}',
                input_model=matcher_input,
                input_payload=matcher_input.model_dump(mode='json'),
                output_type=JudgeResult,
                system_prompt='You judge retail product equivalence conservatively. Return only the structured output requested.',
                user_prompt=prompt,
                model_settings={
                    'max_tokens': int(judge_cfg.get('max_tokens', 6000)),
                    'temperature': 0.0,
                    'openai_reasoning_effort': judge_cfg.get('reasoning_effort', 'medium'),
                    'extra_body': {'usage': {'include': True}},
                },
                env=env,
                artifact_root=artifact_root,
                timeout=180,
                attempt=attempt,
            )
        except Exception as e:
            last_error = f'model_call:{type(e).__name__}:{str(e)[:500]}'
            retry_error = str(e)[:1500]
            insert_extraction_reject(con, run_id, retailer_id, comp['product_url'] or comp['name'], f'llm_judge_model_call_attempt_{attempt}', last_error)
            continue
        raw_path.write_text(json.dumps(output.model_dump(mode='json'), ensure_ascii=False), encoding='utf-8')
        try:
            result = validate_judge_result(output.model_dump(mode='json'), candidate_ids)
            return {'result': result, 'error': None, 'response_path': str(raw_path), 'attempt': attempt}
        except (ValidationError, TypeError, ValueError) as e:
            retry_error = str(e)[:1500]
            last_error = f'validation:{str(e)[:500]}'
            insert_extraction_reject(
                con, run_id, retailer_id, comp['product_url'] or comp['name'],
                f'llm_judge_validation_attempt_{attempt}', str(e)[:2000], str(raw_path)
            )
    return {'result': None, 'error': last_error, 'response_path': None, 'attempt': 2}
