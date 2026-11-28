from __future__ import annotations

import json
import os
import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

import logfire
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from .config import BASE_DIR
from .db import insert_agent_step, insert_llm_call, utc_now

OutputT = TypeVar('OutputT', bound=BaseModel)
_MONITORING_CONFIGURED = False


def configure_monitoring() -> None:
    global _MONITORING_CONFIGURED
    if _MONITORING_CONFIGURED:
        return
    load_dotenv(BASE_DIR / '.env')
    token = os.environ.get('LOGFIRE_TOKEN')
    logfire.configure(
        token=token,
        send_to_logfire='if-token-present',
        service_name='ws-analyst',
        environment=os.environ.get('WS_ANALYST_ENV', 'dev'),
        console=False,
        inspect_arguments=False,
        config_dir=BASE_DIR,
        scrubbing=logfire.ScrubbingOptions(extra_patterns=['openrouter', 'tavily']),
    )
    logfire.instrument_pydantic_ai(include_content=False, include_binary_content=False)
    _MONITORING_CONFIGURED = True


def openrouter_model(env: dict[str, str]) -> OpenAIChatModel:
    provider = OpenAICompatibleProvider(
        'openrouter',
        base_url=env['OPENROUTER_BASE_URL'],
        api_key=env['OPENROUTER_API_KEY'],
    )
    return OpenAIChatModel(
        env['OPENROUTER_MODEL'],
        provider=provider,
        profile={
            'supports_json_schema_output': True,
            'supports_json_object_output': True,
            'default_structured_output_mode': 'native',
        },
    )


def safe_step_name(step_key: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', step_key)[:160]


def usage_payload(usage: Any) -> tuple[dict[str, int], float | None]:
    details = usage.details or {}
    payload = {
        'input': int(usage.input_tokens or 0),
        'output': int(usage.output_tokens or 0),
        'cache_read': int(getattr(usage, 'cache_read_tokens', 0) or 0),
        'cache_write': int(getattr(usage, 'cache_write_tokens', 0) or 0),
        'reasoning': int(details.get('reasoning_tokens') or 0),
        'requests': int(usage.requests or 0),
    }
    cost = getattr(usage, 'cost', None)
    if isinstance(cost, Decimal):
        cost_value = float(cost)
    elif cost is None:
        cost_value = None
    else:
        cost_value = float(cost)
    return payload, cost_value


def write_json_artifact(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    return str(path)


def run_structured_agent(
    con: sqlite3.Connection,
    *,
    run_id: int,
    agent_name: str,
    step_key: str,
    purpose: str,
    input_model: BaseModel,
    input_payload: dict[str, Any] | None,
    output_type: type[OutputT],
    system_prompt: str,
    user_prompt: Any,
    model_settings: dict[str, Any],
    env: dict[str, str],
    artifact_root: Path,
    timeout: float = 180,
    attempt: int = 1,
) -> tuple[OutputT, dict[str, int], float | None, str, str]:
    configure_monitoring()
    if input_payload is None:
        input_payload = input_model.model_dump(mode='json')
    safe = safe_step_name(step_key)
    input_ref = write_json_artifact(artifact_root / f'{safe}.input.json', input_payload)
    started = utc_now()
    status = 'completed'
    output: OutputT | None = None
    usage: dict[str, int] = {'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 0}
    cost: float | None = None
    error_class = None
    try:
        with logfire.span('agent_step', run_id=run_id, agent=agent_name, step_key=step_key, input_ref=input_ref):
            agent = Agent(
                openrouter_model(env),
                output_type=NativeOutput(output_type, strict=False),
                system_prompt=system_prompt,
                model_settings=model_settings,
                retries=1,
                name=agent_name,
            )
            result = agent.run_sync(user_prompt, timeout=timeout)
            output = result.output
            usage, cost = usage_payload(result.usage)
    except Exception as exc:
        status = 'failed'
        error_class = type(exc).__name__
        insert_agent_step(
            con, run_id, agent_name, step_key, attempt, status, input_ref, None,
            usage['input'], usage['output'], usage['reasoning'], cost, started, utc_now(), error_class,
        )
        raise

    output_payload = {
        'output': output.model_dump(mode='json'),
        'usage': usage,
        'cost_usd': cost,
    }
    output_ref = write_json_artifact(artifact_root / f'{safe}.output.json', output_payload)
    insert_agent_step(
        con, run_id, agent_name, step_key, attempt, status, input_ref, output_ref,
        usage['input'], usage['output'], usage['reasoning'], cost, started, utc_now(), error_class,
    )
    insert_llm_call(con, run_id, purpose, env['OPENROUTER_MODEL'], usage, cost)
    logfire.info(
        'agent_step_completed', run_id=run_id, agent=agent_name, step_key=step_key,
        input_tokens=usage['input'], output_tokens=usage['output'], reasoning_tokens=usage['reasoning'],
        cost_usd=cost, input_ref=input_ref, output_ref=output_ref,
    )
    return output, usage, cost, input_ref, output_ref
