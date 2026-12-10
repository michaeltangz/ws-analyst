#!/usr/bin/env python3
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from ws_analyst.analysis import analyze
from ws_analyst.full_report import write_full_report_outputs


def main():
    root = Path(__file__).resolve().parents[1]
    run_id = int(sys.argv[1]) if len(sys.argv) > 1 else 46
    con = sqlite3.connect(root / 'data' / 'ws_analyst.sqlite')
    con.row_factory = sqlite3.Row
    analysis = analyze(con, run_id, persist=False)
    html_path, csv_path = write_full_report_outputs(con, run_id, analysis, root / 'data')
    print(html_path, html_path.stat().st_size)
    print(csv_path, csv_path.stat().st_size)


if __name__ == '__main__':
    main()
