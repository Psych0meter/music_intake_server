#!/usr/bin/env python3
"""
Applies pending database migrations from migrations/*.sql, in filename
order, tracked via a schema_version table so each file is applied
exactly once per database, ever. This deliberately runs as a standalone
step - NOT auto-triggered inside server.py/recognize.py on every
connection - so schema changes are an explicit, auditable action rather
than something that silently happens the first time any process
happens to connect.

Usage:
    python3 migrate.py              # apply any pending migrations
    python3 migrate.py --status     # show applied/pending, change nothing
    python3 migrate.py --dry-run    # show what WOULD be applied, without applying it

Run manually after deploying new code, or automatically via the
music-migrate.service systemd unit (see docs/CONFIGURATION.md) which
both music-recognize.service and music-review-ui.service depend on.
"""
import argparse
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

APP_ROOT = Path(os.environ.get("MUSIC_INTAKE_ROOT", "/opt/music-intake"))

DB_PATH = Path(os.environ.get("MUSIC_DB_PATH", APP_ROOT / "db" / "queue.sqlite3"))
MIGRATIONS_DIR = APP_ROOT / "migrations"

def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "version TEXT PRIMARY KEY, "
        "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    return conn


def discover_migrations():
    return sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: p.name)


def applied_versions(conn):
    return {row[0] for row in conn.execute("SELECT version FROM schema_version")}


_SAFE_VERSION = re.compile(r"^[A-Za-z0-9_.-]+$")
BACKUPS_TO_KEEP = 3


def apply_migration(conn, path):
    """Apply one migration and record it in a single transaction.

    SQLite DDL is transactional, so a migration that fails halfway is rolled
    back completely. Without this, a crash between the script and the
    schema_version insert (or a failure midway through a multi-statement file)
    left the schema half-changed and un-recorded; re-running then failed on
    the first non-idempotent statement (e.g. ALTER TABLE ADD COLUMN) and,
    because the services require this unit, kept both of them from starting.
    """
    if not _SAFE_VERSION.match(path.stem):
        raise ValueError(f"Unsupported migration file name: {path.name}")
    script = path.read_text()
    try:
        conn.executescript(
            "BEGIN;\n"
            f"{script}\n;\n"
            f"INSERT INTO schema_version (version) VALUES ('{path.stem}');\n"
            "COMMIT;"
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def backup_database(conn):
    """Copy the live database next to itself before changing its schema.

    Some migrations (e.g. 0012) drop columns and cannot be undone by
    reverting the code. Returns the backup path. Only the newest
    BACKUPS_TO_KEEP backups are retained.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = DB_PATH.with_name(f"{DB_PATH.name}.pre-migrate-{stamp}.bak")
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    old = sorted(DB_PATH.parent.glob(f"{DB_PATH.name}.pre-migrate-*.bak"))
    for stale in old[:-BACKUPS_TO_KEEP]:
        stale.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description="Apply Music Intake database migrations")
    parser.add_argument("--status", action="store_true", help="Show applied/pending migrations and exit")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be applied, without applying it")
    parser.add_argument("--no-backup", action="store_true", help="Skip the pre-migration database backup")
    args = parser.parse_args()

    if not MIGRATIONS_DIR.exists():
        raise FileNotFoundError(
            f"Migration directory not found: {MIGRATIONS_DIR}"
        )

    conn = get_connection()
    applied = applied_versions(conn)
    migrations = discover_migrations()
    pending = [m for m in migrations if m.stem not in applied]

    if args.status:
        for m in migrations:
            status = "applied" if m.stem in applied else "PENDING"
            print(f"  [{status:7s}] {m.name}")
        print(f"\n{len(applied)} applied, {len(pending)} pending")
        return

    if not pending:
        print("Database is up to date - no pending migrations.")
        return

    # Back up only an existing, populated database - a fresh install has
    # nothing worth preserving.
    if pending and applied and not args.dry_run and not args.no_backup:
        print(f"Backed up database to {backup_database(conn)}")

    for m in pending:
        if args.dry_run:
            print(f"[dry-run] would apply: {m.name}")
            continue
        print(f"Applying {m.name} ...", end=" ")
        try:
            apply_migration(conn, m)
            print("OK")
        except Exception as e:
            print("FAILED")
            print(f"  {e}", file=sys.stderr)
            sys.exit(1)

    if not args.dry_run:
        print(f"\nDatabase is now up to date ({len(applied) + len(pending)} migrations applied).")


if __name__ == "__main__":
    main()
