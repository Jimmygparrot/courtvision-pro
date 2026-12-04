"""Diagnose why the PostgreSQL history connection fails (read-only, secret-safe).

Reads the same COURTVISION_DB_* environment variables as the app and prints one
line per stage: config, dns, tcp, tls, login. It runs SELECT statements only,
inside a read-only session, keeps TLS verification on, and prints no password
(or its length), connection string or certificate text.

Exit codes: 0 the connection works, 1 a stage failed (the category is printed).
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db_diagnostics  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", type=Path, help="Write the report as JSON here.")
    args = parser.parse_args(argv)

    report = db_diagnostics.diagnose()
    print(db_diagnostics.render(report))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
