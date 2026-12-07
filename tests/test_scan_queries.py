"""Scanner regressions: SQLite parameter limit and AcoustID result handling."""

import sqlite3
import unittest
from unittest import mock

from test_recognition_matching import recognize  # noqa: E402  (stubs heavy deps)


class KnownMtimeTests(unittest.TestCase):
    def test_libraries_larger_than_sqlites_variable_limit_still_load(self):
        # A `WHERE filepath IN (?, ?, ...)` lookup fails past 32766 parameters
        # ("too many SQL variables"), which stalled the scan loop for good.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE queue (filepath TEXT UNIQUE, mtime REAL)")
        conn.executemany(
            "INSERT INTO queue VALUES (?, ?)",
            ((f"/music/{i}.mp3", float(i)) for i in range(40000)),
        )
        known = recognize.load_known_mtimes(conn)
        self.assertEqual(len(known), 40000)
        self.assertEqual(known["/music/123.mp3"], 123.0)

    def test_errored_rows_still_count_as_known(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE queue (filepath TEXT UNIQUE, mtime REAL, error TEXT)")
        conn.execute("INSERT INTO queue VALUES ('/bad.mp3', 5.0, 'unreadable')")
        self.assertIn("/bad.mp3", recognize.load_known_mtimes(conn))


class AcoustIDTests(unittest.TestCase):
    def lookup(self, results):
        with mock.patch.object(recognize.acoustid, "match", return_value=results), \
                mock.patch.object(recognize.time, "sleep"):
            return recognize.acoustid_lookup(recognize.Path("/x.mp3"), api_key="key")

    def test_metadata_less_first_result_does_not_mask_a_usable_one(self):
        artist, title, score = self.lookup(
            [(0.95, "r1", None, None), (0.80, "r2", "Song", "Band")]
        )
        self.assertEqual((artist, title, score), ("Band", "Song", 0.80))

    def test_no_usable_result_reports_zero_score(self):
        self.assertEqual(self.lookup([(0.9, "r1", None, None)]), (None, None, 0.0))


if __name__ == "__main__":
    unittest.main()
