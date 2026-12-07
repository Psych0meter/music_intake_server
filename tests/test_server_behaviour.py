"""Behavioural tests for the review UI: auth, CSRF, filename safety, moves."""

import base64
import errno
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_TMP = Path(tempfile.mkdtemp(prefix="intake-test-")).resolve()
PASSWORD = "pässword-for-tests"  # non-ASCII on purpose
os.environ.update(
    {
        "MUSIC_INTAKE_ROOT": str(_TMP / "opt"),
        "MUSIC_INTAKE_NAS": str(_TMP / "nas"),
        "MUSIC_INTAKE_USERNAME": "tester",
        "MUSIC_INTAKE_PASSWORD": PASSWORD,
        "MUSIC_INTAKE_SECRET_KEY": "k" * 40,
    }
)
sys.path.insert(0, str(ROOT / "app"))
import server  # noqa: E402


def _basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


AUTH = _basic("tester", PASSWORD)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="intake-case-")).resolve()
        self.db_path = self.tmp / "queue.sqlite3"
        conn = sqlite3.connect(self.db_path)
        for migration in sorted((ROOT / "migrations").glob("*.sql")):
            conn.executescript(migration.read_text())
        conn.commit()
        conn.close()
        patcher = mock.patch.object(server, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = server.app.test_client()

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def csrf(self):
        self.client.get("/api/scan-status", headers=AUTH)
        with self.client.session_transaction() as sess:
            return sess["csrf_token"]

    def post(self, url, **kwargs):
        headers = {**AUTH, "X-CSRF-Token": self.csrf()}
        return self.client.post(url, headers=headers, **kwargs)


class AuthTests(ServerTestCase):
    def test_non_ascii_credentials_are_rejected_not_a_server_error(self):
        # hmac.compare_digest() raises TypeError on non-ASCII str arguments.
        response = self.client.get("/api/scan-status", headers=_basic("é", "x"))
        self.assertEqual(response.status_code, 401)

    def test_non_ascii_password_can_log_in(self):
        response = self.client.get("/api/scan-status", headers=AUTH)
        self.assertEqual(response.status_code, 200)

    def test_missing_credentials_are_rejected(self):
        self.assertEqual(self.client.get("/api/scan-status").status_code, 401)

    def test_template_placeholder_credentials_fail_closed(self):
        with mock.patch.object(server, "_AUTH_PASSWORD", "CHANGE_ME_TO_A_LONG_RANDOM_PASSWORD"):
            response = self.client.get(
                "/api/scan-status",
                headers=_basic("tester", "CHANGE_ME_TO_A_LONG_RANDOM_PASSWORD"),
            )
        self.assertEqual(response.status_code, 503)

    def test_state_changing_request_needs_csrf_token(self):
        self.assertEqual(
            self.client.post("/api/scan/pause", headers=AUTH).status_code, 403
        )
        self.assertEqual(self.post("/api/scan/pause").status_code, 200)


class FilenameTests(unittest.TestCase):
    def test_leading_dot_is_not_left_hidden(self):
        # beets ignores '.*' by default, so a hidden staging name is never imported.
        self.assertFalse(server.sanitize_filename(".38 Special").startswith("."))
        self.assertFalse(server.sanitize_filename("..Hidden").startswith("."))

    def test_smb_and_path_hostile_characters_are_replaced(self):
        self.assertEqual(server.sanitize_filename("AC/DC"), "AC_DC")
        self.assertEqual(server.sanitize_filename('Who?: "Now"'), "Who__ _Now_")
        self.assertEqual(server.sanitize_filename("a\x00b\nc"), "a_b_c")

    def test_trailing_dots_and_spaces_are_stripped(self):
        self.assertEqual(server.sanitize_filename("Title. . "), "Title")

    def test_empty_and_dot_only_values_fall_back_to_unknown_in_callers(self):
        self.assertEqual(server.sanitize_filename(""), "")
        self.assertEqual(server.sanitize_filename(None), "")
        self.assertEqual(server.sanitize_filename("..."), "___")

    def test_long_names_are_truncated_on_a_character_boundary(self):
        result = server.sanitize_filename("é" * 300)
        self.assertLessEqual(len(result.encode("utf-8")), 180)
        result.encode("utf-8")  # must still be valid


class SafeMoveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="intake-move-")).resolve()
        self.src = self.tmp / "src.mp3"
        self.src.write_bytes(b"audio")
        self.dest_dir = self.tmp / "dest"
        self.dest_dir.mkdir()
        self.dest = self.dest_dir / "song.mp3"

    def test_same_filesystem_rename(self):
        server._safe_move(self.src, self.dest)
        self.assertEqual(self.dest.read_bytes(), b"audio")
        self.assertFalse(self.src.exists())

    def test_cross_filesystem_copy_is_never_visible_half_written(self):
        seen_during_copy = []
        real_copy = server.shutil.copy2

        def spying_copy(src, dst, *a, **kw):
            real_copy(src, dst, *a, **kw)
            seen_during_copy.extend(p.name for p in self.dest_dir.iterdir())

        exdev = OSError(errno.EXDEV, "cross-device link")
        with mock.patch.object(server.os, "rename", side_effect=exdev), \
                mock.patch.object(server.shutil, "copy2", spying_copy):
            server._safe_move(self.src, self.dest)

        self.assertNotIn("song.mp3", seen_during_copy)
        self.assertTrue(all(n.startswith(".") for n in seen_during_copy))
        self.assertEqual(self.dest.read_bytes(), b"audio")
        self.assertFalse(self.src.exists())
        self.assertEqual([p.name for p in self.dest_dir.iterdir()], ["song.mp3"])

    def test_failed_copy_leaves_source_and_no_partial_file(self):
        exdev = OSError(errno.EXDEV, "cross-device link")
        with mock.patch.object(server.os, "rename", side_effect=exdev), \
                mock.patch.object(server.shutil, "copy2", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                server._safe_move(self.src, self.dest)
        self.assertTrue(self.src.exists())
        self.assertEqual(list(self.dest_dir.iterdir()), [])


class RouteTests(ServerTestCase):
    def insert(self, **fields):
        fields.setdefault("filepath", str(self.tmp / "x.mp3"))
        columns = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        conn = self.db()
        cur = conn.execute(f"INSERT INTO queue ({columns}) VALUES ({marks})", list(fields.values()))
        conn.commit()
        conn.close()
        return cur.lastrowid

    def test_duplicates_endpoint_handles_rows_without_a_hash(self):
        item_id = self.insert(error="unreadable")
        response = self.client.get(f"/api/duplicates/{item_id}", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["duplicates"], [])

    def test_scan_status_start_time_is_explicit_utc(self):
        conn = self.db()
        conn.execute(
            "INSERT INTO scan_status (id, total, processed, updated_at) "
            "VALUES (1, 5, 1, '2026-12-07 11:26:58')"
        )
        conn.commit()
        conn.close()
        data = self.client.get("/api/scan-status", headers=AUTH).get_json()
        self.assertEqual(data["start_time"], "2026-12-07T11:26:58Z")

    def test_approve_batch_rejects_malformed_payloads(self):
        for body in ([], {"ids": "1"}, {"ids": [], "edits": []}, {"ids": [], "edits": {"1": "x"}},
                     {"ids": [], "edits": {"abc": {}}}):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/approve-batch", json=body).status_code, 400)

    def test_approving_a_dot_named_artist_stages_a_visible_path(self):
        scan_root = self.tmp / "source"
        scan_root.mkdir()
        track = scan_root / "track.mp3"
        track.write_bytes(b"audio")
        roots_file = _TMP / "opt" / "config" / "scan_roots.txt"
        roots_file.parent.mkdir(parents=True, exist_ok=True)
        roots_file.write_text(f"{scan_root}\n")
        item_id = self.insert(
            filepath=str(track), artist=".38 Special", album="Wild-Eyed Southern Boys",
            title="Hold On Loosely",
        )

        response = self.post(f"/api/approve/{item_id}")

        self.assertEqual(response.status_code, 200, response.get_json())
        staged = list(server.APPROVED.rglob("*.mp3"))
        self.assertEqual(len(staged), 1)
        relative = staged[0].relative_to(server.APPROVED)
        self.assertFalse(any(part.startswith(".") for part in relative.parts), relative)


if __name__ == "__main__":
    unittest.main()
