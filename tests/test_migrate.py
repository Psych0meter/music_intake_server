"""Tests for the migration runner: full chain, atomicity, and backups."""

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import migrate  # noqa: E402


class MigrateTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="intake-migrate-")).resolve()
        self.db_path = self.tmp / "queue.sqlite3"
        for name, value in (("DB_PATH", self.db_path), ("MIGRATIONS_DIR", self.tmp / "migrations")):
            patcher = mock.patch.object(migrate, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.tmp / "migrations").mkdir()
        self.conn = migrate.get_connection()
        self.addCleanup(self.conn.close)

    def write(self, name, sql):
        (self.tmp / "migrations" / name).write_text(sql)

    def tables(self):
        return {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class MigrationChainTests(MigrateTestCase):
    def test_every_shipped_migration_applies_in_order(self):
        with mock.patch.object(migrate, "MIGRATIONS_DIR", ROOT / "migrations"):
            for path in migrate.discover_migrations():
                migrate.apply_migration(self.conn, path)
            applied = migrate.applied_versions(self.conn)
        self.assertEqual(applied, {p.stem for p in (ROOT / "migrations").glob("*.sql")})
        queue_columns = {r[1] for r in self.conn.execute("PRAGMA table_info(queue)")}
        self.assertNotIn("confidence", queue_columns)
        self.assertIn("file_quarantine", self.tables())


class AtomicityTests(MigrateTestCase):
    def test_failed_migration_is_rolled_back_and_not_recorded(self):
        self.write("0001_ok.sql", "CREATE TABLE a (id INTEGER);")
        self.write("0002_bad.sql", "CREATE TABLE b (id INTEGER);\nALTER TABLE missing ADD COLUMN x;")
        first, second = migrate.discover_migrations()

        migrate.apply_migration(self.conn, first)
        with self.assertRaises(sqlite3.Error):
            migrate.apply_migration(self.conn, second)

        self.assertIn("a", self.tables())
        self.assertNotIn("b", self.tables())  # half-applied DDL must not survive
        self.assertEqual(migrate.applied_versions(self.conn), {"0001_ok"})
        self.assertFalse(self.conn.in_transaction)

    def test_a_fixed_migration_can_be_retried_after_a_failure(self):
        self.write("0001_retry.sql", "CREATE TABLE t (id INTEGER);\nBROKEN STATEMENT;")
        path = migrate.discover_migrations()[0]
        with self.assertRaises(sqlite3.Error):
            migrate.apply_migration(self.conn, path)
        self.write("0001_retry.sql", "CREATE TABLE t (id INTEGER);")
        migrate.apply_migration(self.conn, path)
        self.assertIn("t", self.tables())


class BackupTests(MigrateTestCase):
    def test_backup_contains_the_data_and_old_backups_are_pruned(self):
        self.conn.execute("CREATE TABLE keep (v TEXT)")
        self.conn.execute("INSERT INTO keep VALUES ('precious')")
        self.conn.commit()

        stamps = iter(f"20260101-00000{i}" for i in range(6))
        with mock.patch.object(migrate.time, "strftime", lambda fmt: next(stamps)):
            paths = [migrate.backup_database(self.conn) for _ in range(5)]

        remaining = sorted(self.tmp.glob("queue.sqlite3.pre-migrate-*.bak"))
        self.assertEqual(remaining, paths[-migrate.BACKUPS_TO_KEEP:])
        copy = sqlite3.connect(remaining[-1])
        self.assertEqual(copy.execute("SELECT v FROM keep").fetchone()[0], "precious")
        copy.close()

    def test_time_module_is_what_the_backup_name_uses(self):
        self.assertIs(migrate.time, time)


if __name__ == "__main__":
    unittest.main()
