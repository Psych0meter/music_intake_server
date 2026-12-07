#!/usr/bin/env python3
import errno
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file, session

from settings import get_settings, update_settings, SETTINGS_SCHEMA, SECRET_KEYS

# --- Setup ---
# Both roots default to the production layout; the environment overrides exist
# so the app (and its tests) can run against a scratch directory.
APP_ROOT = Path(os.environ.get("MUSIC_INTAKE_ROOT", "/opt/music-intake"))
LOG_DIR = APP_ROOT / "logs"
SCAN_ROOTS_FILE = APP_ROOT / "config" / "scan_roots.txt"
DB_PATH = Path(os.environ.get("MUSIC_DB_PATH", APP_ROOT / "db" / "queue.sqlite3"))
NAS_INTAKE = Path(os.environ.get("MUSIC_INTAKE_NAS", "/mnt/nas-intake"))
APPROVED = NAS_INTAKE / "approved"
REJECTED = NAS_INTAKE / "rejected"
QUARANTINE = NAS_INTAKE / ".quarantine"

app = Flask(__name__)
app.secret_key = os.environ.get("MUSIC_INTAKE_SECRET_KEY")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("MUSIC_INTAKE_COOKIE_SECURE", "0").lower()
    in {"1", "true", "yes"},
)

# --- Request security ---
# The UI fails closed when its credentials or signing key are not configured.
# HTTP Basic auth keeps this small single-operator service dependency-free;
# session-bound CSRF tokens protect state-changing browser requests.
_AUTH_USERNAME = os.environ.get("MUSIC_INTAKE_USERNAME", "")
_AUTH_PASSWORD = os.environ.get("MUSIC_INTAKE_PASSWORD", "")
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# config/secrets.env.example ships these markers; a deployment that still has
# them is running with publicly known credentials, so treat it as unconfigured.
_PLACEHOLDER_MARKER = "CHANGE_ME"


def _credentials_configured():
    secret = app.secret_key or ""
    if not _AUTH_USERNAME or not _AUTH_PASSWORD or len(secret) < 32:
        return False
    return not any(
        _PLACEHOLDER_MARKER in value
        for value in (_AUTH_USERNAME, _AUTH_PASSWORD, secret)
    )


def _constant_time_equals(supplied, expected):
    """Compare as UTF-8 bytes: hmac.compare_digest raises TypeError (a 500)
    for str arguments containing non-ASCII characters."""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


@app.before_request
def protect_review_ui():
    if not _credentials_configured():
        app.logger.error(
            "Review UI unavailable: set MUSIC_INTAKE_USERNAME, "
            "MUSIC_INTAKE_PASSWORD, and a 32+ character MUSIC_INTAKE_SECRET_KEY "
            "(values containing CHANGE_ME are template placeholders)"
        )
        return jsonify({"error": "Review UI authentication is not configured"}), 503

    auth = request.authorization
    supplied_user = auth.username if auth and auth.username else ""
    supplied_password = auth.password if auth and auth.password else ""
    user_ok = _constant_time_equals(supplied_user, _AUTH_USERNAME)
    password_ok = _constant_time_equals(supplied_password, _AUTH_PASSWORD)
    if not auth or auth.type.lower() != "basic" or not (user_ok and password_ok):
        response = jsonify({"error": "Authentication required"})
        response.status_code = 401
        response.headers["WWW-Authenticate"] = 'Basic realm="Music Intake", charset="UTF-8"'
        return response

    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)

    if request.method in _UNSAFE_METHODS:
        supplied_token = request.headers.get("X-CSRF-Token", "")
        expected_token = session.get("csrf_token", "")
        if not expected_token or not supplied_token or not hmac.compare_digest(
            supplied_token, expected_token
        ):
            return jsonify({"error": "CSRF token missing or invalid"}), 403


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


# --- Logging ---

def setup_logging():
    import logging
    from logging.handlers import RotatingFileHandler

    log_dir = LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)

    # Configure root logger (captures Flask logs)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # Remove existing handlers
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # File handler for web.log
    file_handler = RotatingFileHandler(
        log_dir / "web.log",
        maxBytes=10*1024*1024,  # 10MB
        backupCount=5
    )
    file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
    root_logger.addHandler(file_handler)

    # Console handler (optional)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
    root_logger.addHandler(console_handler)

    return root_logger

# Initialize logging
logger = setup_logging()
app.logger = logger  # Connect Flask's logger to our logger

# --- Helpers ---
def load_scan_roots():
    if not SCAN_ROOTS_FILE.is_file():
        return []
    roots = []
    for line in SCAN_ROOTS_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = Path(line)
        if p.is_dir():
            roots.append(p.resolve())
    return roots

def allowed_roots():
    """Directories the app is permitted to serve or manage files in."""
    return load_scan_roots() + [APPROVED.resolve(), REJECTED.resolve()]


def _path_is_within(path, roots):
    """Return True only when a resolved path is equal to or below a root."""
    path = Path(path).resolve()
    for root in roots:
        try:
            path.relative_to(Path(root).resolve())
            return True
        except ValueError:
            continue
    return False


def _managed_file(filepath, roots=None):
    """Resolve and validate a regular managed file before touching it.

    Reject symlinks at the leaf to avoid moving/deleting a link when its
    target may be outside the configured music directories.
    """
    candidate = Path(filepath)
    if candidate.is_symlink():
        raise ValueError("Symbolic links cannot be moved or deleted")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("File does not exist or cannot be resolved") from exc
    if not resolved.is_file():
        raise ValueError("Path is not a regular file")
    roots = allowed_roots() if roots is None else roots
    if not _path_is_within(resolved, roots):
        raise ValueError("File is outside configured music directories")
    return resolved

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

# Characters that are control codes, path separators, or rejected by SMB/CIFS
# and Windows-style filesystems (a NAS mount is commonly one of those).
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*]')
# Leaves room for a " (N)" collision suffix and the extension under the
# usual 255-byte filename limit.
_MAX_NAME_BYTES = 180


def sanitize_filename(name):
    """Make a tag value safe to use as one path component on the staging area.

    Leading dots are replaced rather than kept: a hidden name such as
    ".38 Special" would be skipped by beets' default `ignore: ['.*', ...]`,
    so the approved file would never be imported.
    """
    if not name:
        return ""
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", str(name)).strip()
    cleaned = re.sub(r"^\.+", lambda m: "_" * len(m.group()), cleaned)
    cleaned = cleaned.rstrip(". ")
    if len(cleaned.encode("utf-8")) > _MAX_NAME_BYTES:
        cleaned = cleaned.encode("utf-8")[:_MAX_NAME_BYTES].decode("utf-8", "ignore").rstrip(". ")
    return cleaned

def human_size(num_bytes):
    if num_bytes is None:
        return "?"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024

def human_duration(seconds):
    if seconds is None:
        return "?"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    return f"{m}:{s:02d}"

def relative_source(filepath_str):
    p = Path(filepath_str)
    for root in load_scan_roots():
        try:
            return str(p.relative_to(root))
        except ValueError:
            continue
    return filepath_str

# --- Approve/Reject/Rescan Helpers ---
def _safe_move(src, dest):
    """Move a file so a half-written copy is never visible at `dest`.

    The NAS source and the intake share are usually different mounts, where
    shutil.move() degrades to copy-then-delete straight onto the final name -
    the beets timer could import a partially copied file. On the same
    filesystem a plain rename is atomic; across filesystems copy to a hidden
    temporary name (beets ignores dotfiles) and rename into place at the end.
    """
    src, dest = Path(src), Path(dest)
    try:
        os.rename(src, dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    partial = dest.with_name(f".intake-{os.getpid()}-{time.time_ns()}.partial")
    try:
        shutil.copy2(src, partial)
        os.replace(partial, dest)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    try:
        src.unlink()
    except OSError:
        # Do not leave two copies behind if the original cannot be removed.
        dest.unlink(missing_ok=True)
        raise


def _unique_dest(dest_file):
    """Return dest_file, or a "name (1).ext", "name (2).ext", ... variant
    if it already exists, so approving/rejecting a second file never
    silently clobbers a file already sitting at that destination."""
    if not dest_file.exists():
        return dest_file
    stem, suffix = dest_file.stem, dest_file.suffix
    n = 1
    while True:
        candidate = dest_file.with_name(f"{stem} ({n}){suffix}")
        if not candidate.exists():
            return candidate
        n += 1

def _approve_one(conn, item_id):
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return False, "not found"
    if row["error"]:
        return False, "Cannot approve unreadable files"
    artist = sanitize_filename(row["artist"]) or "Unknown Artist"
    album = sanitize_filename(row["album"]) or "Unknown Album"
    title = sanitize_filename(row["title"]) or "Unknown Title"
    try:
        src = _managed_file(row["filepath"], load_scan_roots())
    except ValueError as e:
        return False, str(e)
    extension = src.suffix
    dest_dir = APPROVED / artist / album
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = _unique_dest(dest_dir / f"{title}{extension}")
        _safe_move(src, dest_file)
    except Exception as e:
        return False, f"File system move failed: {e!s}"
    conn.execute("UPDATE queue SET status = 'approved' WHERE id = ?", (item_id,))
    conn.commit()
    return True, None

def _reject_one(conn, item_id):
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return False, "not found"
    try:
        src = _managed_file(row["filepath"], load_scan_roots())
        REJECTED.mkdir(parents=True, exist_ok=True)
        dest = _unique_dest(REJECTED / src.name)
        _safe_move(src, dest)
    except Exception as e:
        return False, f"Failed to move file to rejected: {e!s}"
    conn.execute("UPDATE queue SET status = 'rejected' WHERE id = ?", (item_id,))
    conn.commit()
    return True, None

def _rescan_one(conn, item_id):
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return False, "not found"
    conn.execute("DELETE FROM queue WHERE id = ?", (item_id,))
    conn.commit()
    return True, None

def _delete_one(conn, item_id):
    """Quarantine a queue item so deletion can be undone safely."""
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return False, "not found"
    try:
        src = _managed_file(row["filepath"])
        QUARANTINE.mkdir(parents=True, exist_ok=True)
        quarantine_id = f"{int(item_id)}-{time.time_ns()}"
        quarantine_dir = QUARANTINE / quarantine_id
        quarantine_dir.mkdir(parents=False, exist_ok=False)
        quarantined = quarantine_dir / src.name
        try:
            _safe_move(src, quarantined)
            conn.execute(
                "INSERT INTO file_quarantine "
                "(queue_id, original_filepath, quarantine_filepath, queue_data) "
                "VALUES (?, ?, ?, ?)",
                (int(item_id), str(src), str(quarantined), json.dumps(dict(row))),
            )
            conn.execute("DELETE FROM queue WHERE id = ?", (item_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            if quarantined.exists() and not src.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                _safe_move(quarantined, src)
            try:
                quarantine_dir.rmdir()
            except OSError:
                pass
            raise
    except Exception as e:
        return False, f"Failed to quarantine file: {e!s}"
    return True, {"quarantine_id": quarantine_id}


def _restore_quarantined(conn, quarantine_id):
    """Restore a quarantined file and its queue metadata without overwriting."""
    record = conn.execute(
        "SELECT * FROM file_quarantine WHERE id = ?", (quarantine_id,)
    ).fetchone()
    if not record:
        return False, "quarantine item not found"

    try:
        quarantined = _managed_file(record["quarantine_filepath"], [QUARANTINE.resolve()])
        original = Path(record["original_filepath"])
        original_parent = original.parent.resolve()
        if not _path_is_within(original_parent, allowed_roots()):
            raise ValueError("Original path is outside configured music directories")
        original_parent.mkdir(parents=True, exist_ok=True)
        destination = _unique_dest(original_parent / original.name)
        _safe_move(quarantined, destination)
        try:
            data = json.loads(record["queue_data"])
            data.pop("id", None)
            data["filepath"] = str(destination)
            columns = {r[1] for r in conn.execute("PRAGMA table_info(queue)")}
            data = {key: value for key, value in data.items() if key in columns}
            names = list(data)
            placeholders = ", ".join("?" for _ in names)
            conn.execute(
                f"INSERT INTO queue ({', '.join(names)}) VALUES ({placeholders})",
                [data[name] for name in names],
            )
            conn.execute("DELETE FROM file_quarantine WHERE id = ?", (quarantine_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            if destination.exists() and not quarantined.exists():
                quarantined.parent.mkdir(parents=True, exist_ok=True)
                _safe_move(destination, quarantined)
            raise
        try:
            quarantined.parent.rmdir()
        except OSError:
            pass
    except Exception as e:
        return False, f"Failed to restore quarantined file: {e!s}"
    return True, {"filepath": str(destination)}

def _run_batch(conn, ids, fn):
    results = {}
    for item_id in ids:
        try:
            ok, detail = fn(conn, int(item_id))
        except (TypeError, ValueError):
            ok, detail = False, "invalid id"
        results[item_id] = {"ok": ok, "error": None if ok else detail}
        if ok and isinstance(detail, dict):
            results[item_id]["result"] = detail
    return results

# --- Routes ---

@app.route("/")
def index():
    page = request.args.get("page", 1, type=int)
    # Default page size is 20; the Review page exposes a "Rows per page"
    # selector (10/20/50/100) that round-trips through this same query
    # param, same as sort/page/filters.
    per_page = request.args.get("per_page", 20, type=int)
    search_query = request.args.get("q", "").strip()
    show_unrecognized = request.args.get("unrecognized", "0") == "1"
    show_duplicates = request.args.get("duplicates", "0") == "1"

    sort_by = request.args.get("sort", "source")
    order = request.args.get("order", "asc")

    page = max(page, 1)
    per_page = min(max(per_page, 1), 500)

    conn = get_db()

    # Which detector columns to show and offer in the "Columns" dropdown -
    # a disabled detector's column disappears server-side (it has nothing
    # to show for any newly-scanned file), not just client-side hidden.
    settings_values = get_settings(conn)
    detectors_enabled = {
        "songrec": settings_values["songrec_enabled"],
        "acoustid": settings_values["acoustid_enabled"],
        "genius": settings_values["genius_enabled"],
    }

    query_conditions = ["status = 'pending'"]
    query_params = []

    if not show_unrecognized:
        query_conditions.append("(artist IS NOT NULL OR title IS NOT NULL)")

    if show_duplicates:
        query_conditions.append("filehash IN (SELECT filehash FROM queue WHERE status = 'pending' AND filehash IS NOT NULL AND filehash != '' GROUP BY filehash HAVING COUNT(*) > 1)")

    if search_query:
        query_conditions.append(
            "(filepath LIKE ? OR artist LIKE ? OR title LIKE ? OR album LIKE ?)"
        )
        like_param = f"%{search_query}%"
        query_params.extend([like_param, like_param, like_param, like_param])

    where_clause = " WHERE " + " AND ".join(query_conditions)

    sort_map = {
        "source": "filepath",
        "songrec": "sr_artist",
        "acoustid": "ac_artist",
        "genius": "gn_artist",
        "title": "title",
        "artist": "artist",
        "album": "album",
        "size": "filesize",
        "length": "duration",
    }
    db_column = sort_map.get(sort_by, "filepath")
    db_order = "ASC" if order.lower() == "asc" else "DESC"

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM queue {where_clause}", query_params
    ).fetchone()[0]

    total_pages = max(1, math.ceil(total_count / per_page))
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    final_query = f"""
        SELECT * FROM queue
        {where_clause}
        ORDER BY {db_column} {db_order}
        LIMIT ? OFFSET ?
    """
    raw_rows = conn.execute(final_query, query_params + [per_page, offset]).fetchall()

    # Get set of global duplicate filehashes in pending queue to tag row-duplicate classes correctly
    dup_hashes = set()
    dup_rows = conn.execute(
        "SELECT filehash FROM queue WHERE status = 'pending' AND filehash IS NOT NULL AND filehash != '' GROUP BY filehash HAVING COUNT(*) > 1"
    ).fetchall()
    for dr in dup_rows:
        if dr["filehash"]:
            dup_hashes.add(dr["filehash"])

    # Convert all rows to plain dicts and add human-readable fields
    enriched = []
    for r in raw_rows:
        d = dict(r)
        d["size_human"] = human_size(r["filesize"])
        d["duration_human"] = human_duration(r["duration"])
        d["ac_score_human"] = f"{r['ac_score'] * 100:.0f}%" if r["ac_score"] is not None else "-"
        d["error"] = r["error"]
        d["relative_path"] = relative_source(r["filepath"])
        d["is_duplicate"] = (r["filehash"] in dup_hashes) if r["filehash"] else False
        enriched.append(d)

    # Group by filehash - convert duplicates to simplified dicts for JSON serialization
    grouped_rows = []
    hash_groups = {}
    for r in enriched:
        h = r.get("filehash")
        r["duplicates"] = []
        if h:
            if h not in hash_groups:
                hash_groups[h] = r
                grouped_rows.append(r)
            else:
                # Create simplified duplicate entry with only essential fields
                dup_dict = {
                    "id": r["id"],
                    "filepath": r["filepath"],
                    "filehash": r["filehash"],
                    "size_human": r.get("size_human", ""),
                    "duration_human": r.get("duration_human", ""),
                    "filesize": r.get("filesize"),
                    "duration": r.get("duration"),
                    "artist": r.get("artist", ""),
                    "title": r.get("title", ""),
                    "album": r.get("album", ""),
                }
                hash_groups[h]["duplicates"].append(dup_dict)
        else:
            grouped_rows.append(r)

    conn.close()

    return render_template(
        "index.html",
        rows=grouped_rows,
        total_count=total_count,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        search_query=search_query,
        show_unrecognized=show_unrecognized,
        show_duplicates=show_duplicates,
        sort_by=sort_by,
        order=order,
        detectors_enabled=detectors_enabled,
    )

@app.route("/history")
def history():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 50, type=int)
    status_filter = request.args.get("status", "all")
    search_query = request.args.get("q", "").strip()

    page = max(page, 1)
    per_page = min(max(per_page, 1), 500)

    conn = get_db()
    query_conditions = []
    query_params = []

    if status_filter != "all":
        query_conditions.append("status = ?")
        query_params.append(status_filter)

    if search_query:
        query_conditions.append(
            "(filepath LIKE ? OR artist LIKE ? OR title LIKE ? OR album LIKE ?)"
        )
        like_param = f"%{search_query}%"
        query_params.extend([like_param, like_param, like_param, like_param])

    where_clause = " WHERE " + " AND ".join(query_conditions) if query_conditions else ""

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM queue {where_clause}", query_params
    ).fetchone()[0]

    total_pages = max(1, math.ceil(total_count / per_page))
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    final_query = f"""
        SELECT * FROM queue
        {where_clause}
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
    """
    raw_rows = conn.execute(final_query, query_params + [per_page, offset]).fetchall()

    enriched = []
    for r in raw_rows:
        d = dict(r)
        d["size_human"] = human_size(r["filesize"])
        d["duration_human"] = human_duration(r["duration"])
        d["ac_score_human"] = f"{r['ac_score'] * 100:.0f}%" if r["ac_score"] is not None else "-"
        d["error"] = r["error"]
        d["relative_path"] = relative_source(r["filepath"])
        d["status_class"] = {
            'approved': 'badge-success',
            'rejected': 'badge-critical',
            'pending': 'badge-warning',
        }.get(r["status"], 'badge-neutral')
        enriched.append(d)

    conn.close()

    return render_template(
        "history.html",
        rows=enriched,
        total_count=total_count,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        search_query=search_query,
        status_filter=status_filter,
    )

def classify_log_level(line):
    """Single source of truth for a log line's level - used for BOTH the
    line's display color and its data-level (what the level filter
    dropdown matches against). These used to be two separately-written
    conditions in logs.html's template that didn't quite agree (e.g. a
    line matching only "processing" got colored as info but filtered as
    debug, so picking "Info Only" would hide it) - computed once here
    instead, so display and filtering can never disagree."""
    lower = line.lower()
    if '[error]' in lower or 'failed' in lower or 'error' in lower:
        return 'error'
    if '[warn]' in lower or 'warning' in lower:
        return 'warn'
    if '[info]' in lower or 'queued' in lower or 'scanning' in lower or 'processing' in lower:
        return 'info'
    return 'debug'

@app.route("/logs")
def view_logs():
    log_dir = LOG_DIR
    # Keys here double as the `name` passed to /api/clear-log/<name> and
    # /api/download-log/<name> (see logs.html) - they must match
    # KNOWN_LOG_NAMES below and the actual "<name>.log" filename. This
    # used to be 'beets' here vs 'beets-import' everywhere else, so
    # Clear/Download always 404'd ("unknown log") for the beets log only.
    log_files = {
        'recognize': log_dir / 'recognize.log',
        'web': log_dir / 'web.log',
        'beets-import': log_dir / 'beets-import.log'
    }

    logs = {}
    for name, path in log_files.items():
        try:
            if path.exists():
                with open(path, 'r') as f:
                    lines = f.read().splitlines()[-500:]  # Last 500 lines
                    logs[name] = {
                        'content': [{'text': line, 'level': classify_log_level(line)} for line in lines],
                        'path': str(path)
                    }
            else:
                logs[name] = {'content': [], 'path': str(path), 'error': 'File not found'}
        except Exception as e:
            logs[name] = {'content': [], 'path': str(path), 'error': str(e)}

    return render_template("logs.html", logs=logs)

def _utc_iso(sqlite_timestamp):
    """SQLite's CURRENT_TIMESTAMP is UTC without a zone marker, which
    JavaScript's Date() would read as *local* time and skew the ETA by the
    browser's UTC offset. Return an unambiguous ISO-8601 string instead."""
    if not sqlite_timestamp:
        return None
    text = str(sqlite_timestamp)
    return text if "T" in text else text.replace(" ", "T") + "Z"


@app.route("/api/scan-status")
def scan_status():
    conn = get_db()
    row = conn.execute("SELECT * FROM scan_status WHERE id = 1").fetchone()
    conn.close()
    if not row or not row["total"]:
        return jsonify({
            "total": 0, "processed": 0, "percent": 100,
            "current_file": None, "scanning": False, "is_paused": False,
            "start_time": None
        })
    total = row["total"]
    processed = row["processed"] or 0
    is_paused = bool(row["is_paused"]) if "is_paused" in row.keys() else False
    return jsonify({
        "total": total,
        "processed": processed,
        "percent": int((processed / total) * 100) if total else 100,
        "current_file": row["current_file"],
        "scanning": processed < total,
        "is_paused": is_paused,
        "start_time": _utc_iso(row["updated_at"]),
    })

@app.route("/api/scan/pause", methods=["POST"])
def pause_scan():
    conn = get_db()
    conn.execute("UPDATE scan_status SET is_paused = 1 WHERE id = 1")
    conn.commit()
    conn.close()
    return jsonify({"status": "paused"})

@app.route("/api/scan/resume", methods=["POST"])
def resume_scan():
    conn = get_db()
    conn.execute("UPDATE scan_status SET is_paused = 0 WHERE id = 1")
    conn.commit()
    conn.close()
    return jsonify({"status": "resumed"})

@app.route("/api/audio/<int:item_id>")
def audio(item_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not row or row["error"]:
        abort(404)
    try:
        src = _managed_file(row["filepath"])
    except ValueError:
        abort(404)
    return send_file(src, conditional=True)

@app.route("/api/approve/<int:item_id>", methods=["POST"])
def approve(item_id):
    conn = get_db()
    ok, err = _approve_one(conn, item_id)
    conn.close()
    return jsonify({"status": "approved"}) if ok else (jsonify({"error": err}), 400)

@app.route("/api/reject/<int:item_id>", methods=["POST"])
def reject(item_id):
    conn = get_db()
    ok, err = _reject_one(conn, item_id)
    conn.close()
    return jsonify({"status": "rejected"}) if ok else (jsonify({"error": err}), 404)

@app.route("/api/rescan/<int:item_id>", methods=["POST"])
def rescan(item_id):
    conn = get_db()
    ok, err = _rescan_one(conn, item_id)
    conn.close()
    return jsonify({"status": "rescan_queued"}) if ok else (jsonify({"error": err}), 404)

@app.route("/api/delete/<int:item_id>", methods=["POST"])
def delete_item(item_id):
    conn = get_db()
    ok, err = _delete_one(conn, item_id)
    conn.close()
    if not ok:
        return jsonify({"error": err}), 404 if err == "not found" else 400
    return jsonify({"status": "quarantined", **(err or {})})

@app.route("/api/quarantine", methods=["GET"])
def list_quarantined_items():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, queue_id, original_filepath, quarantined_at "
        "FROM file_quarantine ORDER BY quarantined_at DESC, id DESC"
    ).fetchall()
    conn.close()
    return jsonify({"items": [dict(row) for row in rows]})

@app.route("/api/quarantine/<int:quarantine_id>/restore", methods=["POST"])
def restore_quarantined_item(quarantine_id):
    conn = get_db()
    ok, detail = _restore_quarantined(conn, quarantine_id)
    conn.close()
    if not ok:
        status = 404 if "not found" in detail else 400
        return jsonify({"error": detail}), status
    return jsonify({"status": "restored", **detail})

@app.route("/api/delete-batch", methods=["POST"])
def delete_batch():
    """Delete multiple items at once."""
    ids = (request.get_json() or {}).get("ids", [])
    if not ids:
        return jsonify({"error": "No IDs provided"}), 400
    conn = get_db()
    results = _run_batch(conn, ids, _delete_one)
    conn.close()
    failed = {k: v for k, v in results.items() if not v["ok"]}
    if failed:
        return jsonify({"results": results, "failed": failed}), 207
    return jsonify({"results": results})

@app.route("/api/duplicates/<int:item_id>")
def get_duplicates(item_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404

    filehash = row["filehash"]
    if filehash:
        rows = conn.execute(
            "SELECT * FROM queue WHERE filehash = ? ORDER BY id",
            (filehash,)
        ).fetchall()
    else:
        # Rows that failed to read have no hash and so no duplicates; "= NULL"
        # would match nothing and the enriched[0] lookup below would raise.
        rows = [row]

    enriched = []
    for r in rows:
        d = dict(r)
        d["size_human"] = human_size(r["filesize"])
        d["duration_human"] = human_duration(r["duration"])
        d["ac_score_human"] = f"{r['ac_score'] * 100:.0f}%" if r["ac_score"] is not None else "-"
        d["relative_path"] = relative_source(r["filepath"])
        enriched.append(d)

    conn.close()
    return jsonify({"main": enriched[0], "duplicates": enriched[1:]})

@app.route("/api/fuzzy-duplicates/<int:item_id>")
def get_fuzzy_duplicates(item_id):
    """
    Get tracks with similar size and duration (fuzzy duplicate detection).
    Useful for finding duplicates that have different hashes but similar characteristics.
    """
    conn = get_db()
    row = conn.execute("SELECT * FROM queue WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404

    # Get the main track's size and duration
    size = row["filesize"]
    duration = row["duration"]

    if size is None or duration is None:
        conn.close()
        return jsonify({"error": "Cannot find fuzzy duplicates for tracks without size or duration"}), 400

    # Find tracks with similar size (+/- 1KB) and duration (+/- 0.5 seconds)
    # Exclude the main track itself
    fuzzy_dupes = conn.execute("""
        SELECT * FROM queue 
        WHERE id != ? 
        AND filesize IS NOT NULL 
        AND duration IS NOT NULL
        AND ABS(filesize - ?) <= 1024 
        AND ABS(duration - ?) <= 0.5
        ORDER BY ABS(filesize - ?), ABS(duration - ?)
        LIMIT 20
    """, (item_id, size, duration, size, duration)).fetchall()

    enriched = []
    for r in fuzzy_dupes:
        d = dict(r)
        d["size_human"] = human_size(r["filesize"])
        d["duration_human"] = human_duration(r["duration"])
        d["ac_score_human"] = f"{r['ac_score'] * 100:.0f}%" if r["ac_score"] is not None else "-"
        d["relative_path"] = relative_source(r["filepath"])
        d["size_diff"] = r["filesize"] - size
        d["duration_diff"] = r["duration"] - duration
        enriched.append(d)

    conn.close()
    return jsonify({"main": dict(row), "fuzzy_duplicates": enriched})

@app.route("/api/approve-batch", methods=["POST"])
def approve_batch():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    ids = payload.get("ids", [])
    edits = payload.get("edits", {})
    if not isinstance(ids, list) or not isinstance(edits, dict):
        return jsonify({"error": "'ids' must be a list and 'edits' an object"}), 400
    try:
        edit_rows = []
        for item_id, fields in edits.items():
            if not isinstance(fields, dict):
                raise ValueError("each edit must be an object")
            edit_rows.append((fields.get("artist"), fields.get("title"), fields.get("album"), int(item_id)))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid edits payload"}), 400
    conn = get_db()
    try:
        conn.executemany(
            "UPDATE queue SET artist = ?, title = ?, album = ? WHERE id = ?", edit_rows
        )
        conn.commit()
        results = _run_batch(conn, ids, _approve_one)
        return jsonify({"results": results})
    except Exception:
        app.logger.exception("approve-batch failed")
        return jsonify({"error": "Batch approval failed; see web.log"}), 500
    finally:
        conn.close()

@app.route("/api/reject-batch", methods=["POST"])
def reject_batch():
    ids = (request.get_json() or {}).get("ids", [])
    conn = get_db()
    results = _run_batch(conn, ids, _reject_one)
    conn.close()
    return jsonify({"results": results})

@app.route("/api/rescan-batch", methods=["POST"])
def rescan_batch():
    ids = (request.get_json() or {}).get("ids", [])
    conn = get_db()
    results = _run_batch(conn, ids, _rescan_one)
    conn.close()
    return jsonify({"results": results})

@app.route("/api/purge", methods=["POST"])
def purge_queue():
    conn = get_db()
    try:
        conn.execute("DELETE FROM queue WHERE status = 'pending'")
        # generation is bumped so a scan pass already running (with its
        # batch of files already computed in memory) notices the queue
        # was just cleared and stops instead of quietly re-inserting the
        # very rows this just deleted a moment later.
        conn.execute(
            "UPDATE scan_status SET total = 0, processed = 0, current_file = NULL, "
            "is_paused = 0, generation = COALESCE(generation, 0) + 1 WHERE id = 1"
        )
        conn.commit()
        return jsonify({"status": "purged"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

def _settings_response(values):
    """Shapes a settings.get_settings() dict for the API: secret values
    (API keys/tokens) are never echoed back, only whether one is set -
    the Settings page shows a masked placeholder instead of the real
    value and only sends a replacement when the operator types one in."""
    response = {}
    for key in SETTINGS_SCHEMA:
        if key in SECRET_KEYS:
            response[f"{key}_set"] = bool(values.get(key))
        else:
            response[key] = values.get(key)
    return response

@app.route("/settings")
def settings_page():
    return render_template("settings.html")

@app.route("/api/settings")
def api_get_settings():
    conn = get_db()
    try:
        values = get_settings(conn)
    finally:
        conn.close()
    return jsonify(_settings_response(values))

@app.route("/api/settings", methods=["POST"])
def api_update_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    updates = {}
    for key, value in data.items():
        if key in SECRET_KEYS and isinstance(value, str) and value.strip() == "":
            # Blank means keep the current secret; this endpoint cannot clear it.
            continue
        updates[key] = value

    conn = get_db()
    try:
        written = update_settings(conn, updates)
        values = get_settings(conn)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.close()

    return jsonify({"status": "updated", "written": written, **_settings_response(values)})

@app.route("/api/edit/<int:item_id>", methods=["POST"])
def edit(item_id):
    data = request.get_json() or {}
    conn = get_db()
    conn.execute(
        "UPDATE queue SET artist = ?, title = ?, album = ? WHERE id = ?",
        (data.get("artist"), data.get("title"), data.get("album"), item_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "updated"})

KNOWN_LOG_NAMES = {"recognize", "web", "beets-import"}

@app.route("/api/clear-logs", methods=["POST"])
def clear_all_logs():
    """Clear all log files."""
    log_dir = LOG_DIR
    log_files = ['recognize.log', 'web.log', 'beets-import.log']
    
    for log_file in log_files:
        log_path = log_dir / log_file
        try:
            if log_path.exists():
                log_path.write_text('')
        except Exception as e:
            logger.error(f"Failed to clear {log_file}: {e}")
    
    return jsonify({"status": "cleared"})

@app.route("/api/clear-log/<name>", methods=["POST"])
def clear_log(name):
    """Clear a specific log file."""
    if name not in KNOWN_LOG_NAMES:
        return jsonify({"error": "unknown log"}), 404
    log_dir = LOG_DIR
    log_path = log_dir / f"{name}.log"
    
    try:
        if log_path.exists():
            log_path.write_text('')
        return jsonify({"status": "cleared"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/download-log/<name>")
def download_log(name):
    """Download a log file."""
    if name not in KNOWN_LOG_NAMES:
        return jsonify({"error": "unknown log"}), 404
    log_dir = LOG_DIR
    log_path = log_dir / f"{name}.log"
    
    try:
        if log_path.exists():
            return send_file(log_path, as_attachment=True, download_name=f"{name}.log")
        return jsonify({"error": "Log file not found"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    # Localhost by default; set MUSIC_INTAKE_HOST=0.0.0.0 only when the
    # service must be reachable over the LAN and network access is restricted.
    host = os.environ.get("MUSIC_INTAKE_HOST", "127.0.0.1")
    app.run(host=host, port=int(os.environ.get("MUSIC_INTAKE_PORT", "5000")))
