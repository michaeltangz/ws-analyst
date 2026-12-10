#!/usr/bin/env python3
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from ws_analyst.manager_digest import write_manager_digest


def main():
    root = Path(__file__).resolve().parents[1]
    con = sqlite3.connect(root / 'data' / 'ws_analyst.sqlite')
    con.row_factory = sqlite3.Row
    run_id = int(sys.argv[1]) if len(sys.argv) > 1 else 46
    md, html, _analysis = write_manager_digest(con, run_id, root / 'data')
    print(md, md.stat().st_size)
    print(html, html.stat().st_size)


if __name__ == '__main__':
    main()
