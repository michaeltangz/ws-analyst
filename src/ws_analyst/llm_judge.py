from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

from .db import insert_extraction_reject, insert_llm_call
from .extraction import parse_model_json, response_text, usage_and_price
from .matching import parse_quantity, unit_price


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
- Pack-size differences do not automatically prevent equivalence; note them in key_differences.pack.
- If no candidate is the same kind of product, return best_candidate_id=null and is_equivalent=false.
- Never choose the "least wrong" candidate.
- confidence is the equivalence confidence when a candidate is selected. If returning null, confidence is your confidence in the rejection.
- Include every schema field in every response; use null inside key_differences when a difference is unknown.
- Keep reason short and specific.
{retry}

OFFICEMAX PRODUCT:
{json.dumps(competitor, ensure_ascii=False, indent=2)}

WAREHOUSE STATIONERY CANDIDATES:
{json.dumps(candidates, ensure_ascii=False, indent=2)}
'''


def validate_judge_result(data: dict[str, Any], candidate_ids: set[int]) -> JudgeResult:
    result = JudgeResult.model_validate(data)
    if result.best_candidate_id is None and result.is_equivalent:
        raise ValueError('best_candidate_id null requires is_equivalent=false')
    if result.best_candidate_id is not None and not result.is_equivalent:
        raise ValueError('selected candidate requires is_equivalent=true')
    if result.best_candidate_id is not None and result.best_candidate_id not in candidate_ids:
        raise ValueError('best_candidate_id is not one of the supplied candidate ids')
    return result


def judge_candidates(
    con: sqlite3.Connection,
    run_id: int,
    retailer_id: int,
    comp: sqlite3.Row,
    candidate_rows: list[sqlite3.Row],
    env: dict[str, str],
    config: dict[str, Any],
    data_dir: Path,
) -> dict[str, Any]:
    judge_cfg = config.get('llm_judge', {})
    evidence_chars = int(judge_cfg.get('evidence_chars', 900))
    competitors = competitor_payload(comp)
    candidates = [candidate_payload(row, evidence_chars) for row in candidate_rows]
    candidate_ids = {int(row['id']) for row in candidate_rows}
    schema = JudgeResult.model_json_schema()
    client = OpenAI(base_url=env['OPENROUTER_BASE_URL'], api_key=env['OPENROUTER_API_KEY'], timeout=180)
    raw_dir = data_dir / 'llm_raw' / f'run_{run_id}'
    raw_dir.mkdir(parents=True, exist_ok=True)
    retry_error = None
    last_error = None
    for attempt in (1, 2):
        prompt = judge_prompt(competitors, candidates, retry_error)
        try:
            response = client.chat.completions.create(
                model=env['OPENROUTER_MODEL'],
                messages=[
                    {'role': 'system', 'content': 'You judge retail product equivalence conservatively. Return JSON only.'},
                    {'role': 'user', 'content': prompt},
                ],
                response_format={'type': 'json_schema', 'json_schema': {'name': 'product_equivalence_judgment', 'schema': schema, 'strict': False}},
                max_tokens=int(judge_cfg.get('max_tokens', 6000)),
                temperature=0.0,
                reasoning_effort=judge_cfg.get('reasoning_effort', 'medium'),
                extra_body={'usage': {'include': True}},
            )
        except Exception as e:
            last_error = f'model_call:{type(e).__name__}:{str(e)[:500]}'
            insert_extraction_reject(con, run_id, retailer_id, comp['product_url'] or comp['name'], 'llm_judge_model_call', last_error)
            continue
        usage, cost = usage_and_price(response, env['OPENROUTER_MODEL'])
        insert_llm_call(con, run_id, f'llm_judge:product_{int(comp["id"])}:attempt_{attempt}', env['OPENROUTER_MODEL'], usage, cost)
        text = response_text(response)
        raw_path = raw_dir / f'judge_product_{int(comp["id"])}_attempt_{attempt}.txt'
        raw_path.write_text(text, encoding='utf-8')
        try:
            parsed = parse_model_json(text)
            result = validate_judge_result(parsed, candidate_ids)
            return {'result': result, 'error': None, 'response_path': str(raw_path), 'attempt': attempt}
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as e:
            retry_error = str(e)[:1500]
            last_error = f'validation:{str(e)[:500]}'
            insert_extraction_reject(
                con, run_id, retailer_id, comp['product_url'] or comp['name'],
                f'llm_judge_validation_attempt_{attempt}', str(e)[:2000], str(raw_path)
            )
    return {'result': None, 'error': last_error, 'response_path': None, 'attempt': 2}
