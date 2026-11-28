from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / 'data'
DB_PATH = DATA_DIR / 'ws_analyst.sqlite'
CONFIG_PATH = BASE_DIR / 'config' / 'sites.yaml'


def load_config(path: Path | None = None) -> dict[str, Any]:
    with (path or CONFIG_PATH).open('r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def load_environment() -> dict[str, str]:
    load_dotenv(BASE_DIR / '.env')
    required = ['OPENROUTER_API_KEY', 'OPENROUTER_BASE_URL', 'OPENROUTER_MODEL']
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f'Missing required environment variables: {", ".join(missing)}')
    values = {name: os.environ[name] for name in required}
    if os.environ.get('TAVILY_API_KEY'):
        values['TAVILY_API_KEY'] = os.environ['TAVILY_API_KEY']
    return values


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / 'browser_workspaces').mkdir(parents=True, exist_ok=True)
