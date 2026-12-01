"""
Apply migrations/*.sql once each, in order, recording a SHA-256 so an edited migration is detected.

Usage:
    python scripts/migrate.py            # DATABASE_URL, default postgresql:///roboflow
    python scripts/migrate.py --reset    # drop and recreate the database first
"""
import argparse
import hashlib
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]


def reset_database(url: str) -> None:
    name = psycopg.conninfo.conninfo_to_dict(url).get("dbname", "roboflow")
    with psycopg.connect(psycopg.conninfo.make_conninfo(url, dbname="postgres"), autocommit=True) as con:
        con.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        con.execute(f'CREATE DATABASE "{name}"')


def migrate(url: str) -> list[str]:
    applied = []
    with psycopg.connect(url) as con:
        con.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(filename text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz DEFAULT now())")
        done = dict(con.execute("SELECT filename, sha256 FROM schema_migrations").fetchall())
        con.commit()
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if path.name in done:
                if done[path.name] != digest:
                    sys.exit(f"{path.name} changed after it was applied; add a new migration instead")
                continue
            with con.transaction():
                con.execute(path.read_text())
                con.execute("INSERT INTO schema_migrations (filename, sha256) VALUES (%s, %s)", (path.name, digest))
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    url = os.getenv("DATABASE_URL", "postgresql:///roboflow")
    if args.reset:
        reset_database(url)
    names = migrate(url)
    print(f"applied {', '.join(names)}" if names else "database is up to date")
