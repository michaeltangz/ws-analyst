#!/usr/bin/env python3
"""Offline OfficeMax golden baseline: no network, no LLM, saved prose only.

Renders weekly_brief_full.html and report_products.csv from each run's saved
canonical weekly_brief.md, and dumps the analyze(persist=False) dict, into
<out_dir>/run_<id>/. The database is opened read-only and all sockets are
blocked, so this cannot fetch retailer data or call an LLM.

These golden files are the reference for proving OfficeMax output is unchanged
by the multi-competitor refactor. They live under data/ (git-ignored).

    PYTHONPATH=src .venv/bin/python scripts/golden_baseline.py 45 46
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import socket
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def _network_blocked(*_args, **_kwargs):
    raise RuntimeError('network access is blocked during the golden baseline')


def block_network() -> None:
    socket.socket.connect = _network_blocked  # type: ignore[method-assign]
    socket.create_connection = _network_blocked  # type: ignore[assignment]
    socket.getaddrinfo = _network_blocked  # type: ignore[assignment]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render_baseline(db_path: Path, data_dir: Path, out_root: Path, run_ids: list[int]) -> dict[int, dict]:
    from ws_analyst.analysis import analyze
    from ws_analyst.full_report import export_report_products_csv, render_full_report_html

    con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    summary: dict[int, dict] = {}
    try:
        for run_id in run_ids:
            out = out_root / f'run_{run_id}'
            out.mkdir(parents=True, exist_ok=True)
            canonical = data_dir / 'reports' / f'run_{run_id}' / 'weekly_brief.md'
            shutil.copy2(canonical, out / 'weekly_brief.md')
            analysis = analyze(con, run_id, persist=False)
            (out / 'analysis.json').write_text(
                json.dumps(analysis, sort_keys=True, indent=1, ensure_ascii=False, default=str),
                encoding='utf-8',
            )
            html = render_full_report_html(con, run_id, analysis, canonical.read_text(encoding='utf-8'), data_dir)
            (out / 'weekly_brief_full.html').write_text(html, encoding='utf-8')
            export_report_products_csv(con, run_id, analysis, out / 'report_products.csv')
            summary[run_id] = {
                p.name: {'sha256': sha256(p), 'bytes': p.stat().st_size}
                for p in sorted(out.iterdir()) if p.is_file()
            }
    finally:
        con.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('run_ids', nargs='+', type=int)
    parser.add_argument('--data-dir', type=Path, default=ROOT / 'data')
    parser.add_argument('--db', type=Path, default=None, help='defaults to <data-dir>/ws_analyst.sqlite')
    parser.add_argument('--out', type=Path, default=None, help='defaults to <data-dir>/golden/officemax')
    args = parser.parse_args(argv)
    block_network()
    data_dir = args.data_dir.resolve()
    db_path = (args.db or data_dir / 'ws_analyst.sqlite').resolve()
    out_root = (args.out or data_dir / 'golden' / 'officemax').resolve()
    print(json.dumps(render_baseline(db_path, data_dir, out_root, args.run_ids), indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
