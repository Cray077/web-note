import base64
import binascii
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, g, jsonify, make_response, request, send_file, send_from_directory
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from werkzeug.security import check_password_hash, generate_password_hash

MAX_NOTE_BYTES = 5 * 1024 * 1024  # 5 MB per note
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB per image
MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MB (allows base64-encoded images up to 10 MB)
MAX_FILENAME_LEN = 255
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 128
SESSION_COOKIE_NAME = "webnote_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")
_IMAGE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}\.(png|jpg|jpeg|webp|gif)$", re.IGNORECASE)
_DATA_URL_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)
_LOCAL_IMG_MD_RE = re.compile(r"/images/([a-zA-Z0-9_-]{1,64})/([a-zA-Z0-9_-]{1,128}\.(?:png|jpg|jpeg|webp|gif))", re.IGNORECASE)
_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

app = Flask(__name__, static_folder="static")
app.config["NOTES_DIR"] = os.environ.get("NOTES_DIR", "/var/notes")
app.config["IMAGES_DIR"] = os.environ.get(
    "IMAGES_DIR", str(Path(__file__).resolve().parent / "user-images")
)
app.config["MAX_CONTENT_LENGTH"] = MAX_WS_MESSAGE_BYTES
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}

sock = Sock(app)

_init_lock = threading.Lock()
_initialized_dirs: set[str] = set()

_clients_lock = threading.Lock()
_clients: set["WSClient"] = set()

_note_locks_guard = threading.Lock()
_note_locks: dict[int, threading.Lock] = {}


class AppError(Exception):
    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class WSClient:
    def __init__(self, ws, user_id: int, username: str) -> None:
        self.ws = ws
        self.user_id = user_id
        self.username = username
        self._send_lock = threading.Lock()

    def send_json(self, payload: dict) -> bool:
        encoded = json.dumps(payload, separators=(",", ":"))
        with self._send_lock:
            try:
                self.ws.send(encoded)
                return True
            except Exception:
                return False


def _get_note_lock(note_id: int) -> threading.Lock:
    with _note_locks_guard:
        lock = _note_locks.get(note_id)
        if lock is None:
            lock = threading.Lock()
            _note_locks[note_id] = lock
        return lock


def broadcast_to_users(
    payload: dict,
    user_ids: set[int],
    exclude: WSClient | None = None,
) -> None:
    if not user_ids:
        return
    with _clients_lock:
        targets = [c for c in _clients if c.user_id in user_ids and c is not exclude]
    dead: list[WSClient] = []
    for client in targets:
        if not client.send_json(payload):
            dead.append(client)
    if dead:
        with _clients_lock:
            for client in dead:
                _clients.discard(client)


def broadcast_per_user(
    build_payload,
    user_ids: set[int],
    exclude: WSClient | None = None,
) -> None:
    if not user_ids:
        return
    with _clients_lock:
        targets = [c for c in _clients if c.user_id in user_ids and c is not exclude]
    dead: list[WSClient] = []
    cache: dict[int, dict] = {}
    for client in targets:
        payload = cache.get(client.user_id)
        if payload is None:
            payload = build_payload(client.user_id)
            cache[client.user_id] = payload
        if not client.send_json(payload):
            dead.append(client)
    if dead:
        with _clients_lock:
            for client in dead:
                _clients.discard(client)


def get_notes_dir() -> Path:
    return Path(app.config["NOTES_DIR"]).resolve()


def get_images_dir() -> Path:
    return Path(app.config["IMAGES_DIR"]).resolve()


def get_db_path() -> Path:
    return get_notes_dir() / "notes.db"


def get_users_db_path() -> Path:
    custom = app.config.get("USERS_DB_PATH")
    if custom:
        return Path(custom).resolve()
    return get_notes_dir() / "users.db"


def now_epoch() -> int:
    return int(time.time())


def _parse_epoch(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = int(value)
        if num <= 0:
            return None
        return num // 1000 if num > 1_000_000_000_000 else num
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isdigit():
            num = int(raw)
            if num <= 0:
                return None
            return num // 1000 if num > 1_000_000_000_000 else num
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def _rebuild_table_with_epoch_timestamps(
    conn: sqlite3.Connection,
    table_name: str,
    create_sql: str,
    columns: list[str],
) -> None:
    info = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    col_types = {row[1]: (row[2] or "").upper() for row in info}
    needs_rebuild = (
        "created_at" not in col_types
        or "updated_at" not in col_types
        or col_types.get("created_at") != "INTEGER"
        or col_types.get("updated_at") != "INTEGER"
    )
    if not needs_rebuild:
        # Also verify no stray TEXT values exist
        bad = conn.execute(
            f"SELECT 1 FROM {table_name} WHERE typeof(created_at) != 'integer' OR typeof(updated_at) != 'integer' LIMIT 1"
        ).fetchone()
        if bad is None:
            return

    existing_cols = [row[1] for row in info]
    select_sql = ", ".join(existing_cols)
    rows = conn.execute(f"SELECT {select_sql} FROM {table_name}").fetchall()
    idx = {name: i for i, name in enumerate(existing_cols)}
    fallback_now = now_epoch()

    tmp_name = f"{table_name}_epoch_new"
    conn.execute("PRAGMA foreign_keys=OFF;")
    conn.execute(f"DROP TABLE IF EXISTS {tmp_name}")
    conn.execute(create_sql.replace(f"CREATE TABLE IF NOT EXISTS {table_name}", f"CREATE TABLE {tmp_name}", 1))

    placeholders = ", ".join("?" for _ in columns)
    insert_cols = ", ".join(columns)
    for row in rows:
        raw_created = row[idx["created_at"]] if "created_at" in idx else None
        raw_updated = row[idx["updated_at"]] if "updated_at" in idx else None
        created_ep = _parse_epoch(raw_created)
        updated_ep = _parse_epoch(raw_updated)
        if created_ep is None and updated_ep is not None:
            created_ep = updated_ep
        if updated_ep is None and created_ep is not None:
            updated_ep = created_ep
        if created_ep is None:
            created_ep = fallback_now
        if updated_ep is None:
            updated_ep = created_ep

        values = []
        for col in columns:
            if col == "created_at":
                values.append(created_ep)
            elif col == "updated_at":
                values.append(updated_ep)
            elif col in idx:
                values.append(row[idx[col]])
            else:
                values.append(None)
        conn.execute(f"INSERT INTO {tmp_name} ({insert_cols}) VALUES ({placeholders})", values)

    conn.execute(f"DROP TABLE {table_name}")
    conn.execute(f"ALTER TABLE {tmp_name} RENAME TO {table_name}")
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON;")


_USERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
)
"""

_SESSIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
)
"""

_FOLDERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS folders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    owner_id   INTEGER
)
"""

_NOTES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    filename   TEXT NOT NULL,
    path       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    folder_id  INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    owner_id   INTEGER
)
"""

_NOTE_SHARES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS note_shares (
    note_id    INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (note_id, user_id)
)
"""

_FOLDER_SHARES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS folder_shares (
    folder_id  INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (folder_id, user_id)
)
"""


def _migrate_combined_db_if_needed(
    notes_conn: sqlite3.Connection, users_conn: sqlite3.Connection
) -> None:
    """Move legacy users/sessions tables out of notes.db into users.db and drop cross-DB FKs."""
    tables = {
        row[0]
        for row in notes_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    schema_sql = "\n".join(
        row[0] or ""
        for row in notes_conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name IN ('folders','notes','note_shares','folder_shares')"
        ).fetchall()
    )
    has_legacy_users = "users" in tables or "sessions" in tables
    has_user_fk = "REFERENCES users(" in schema_sql
    if not has_legacy_users and not has_user_fk:
        return

    fallback_now = now_epoch()
    if "users" in tables:
        ucols = [r[1] for r in notes_conn.execute("PRAGMA table_info(users)").fetchall()]
        has_upd = "updated_at" in ucols
        rows = notes_conn.execute(
            "SELECT id, username, password_hash, created_at"
            + (", updated_at" if has_upd else "")
            + " FROM users"
        ).fetchall()
        for row in rows:
            c_ep = _parse_epoch(row[3]) or fallback_now
            u_ep = (_parse_epoch(row[4]) if has_upd else None) or c_ep
            users_conn.execute(
                "INSERT OR IGNORE INTO users (id, username, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (row[0], row[1], row[2], c_ep, u_ep),
            )
    if "sessions" in tables:
        scols = [r[1] for r in notes_conn.execute("PRAGMA table_info(sessions)").fetchall()]
        has_upd = "updated_at" in scols
        rows = notes_conn.execute(
            "SELECT token, user_id, created_at"
            + (", updated_at" if has_upd else "")
            + " FROM sessions"
        ).fetchall()
        for row in rows:
            c_ep = _parse_epoch(row[2]) or fallback_now
            u_ep = (_parse_epoch(row[3]) if has_upd else None) or c_ep
            users_conn.execute(
                "INSERT OR IGNORE INTO sessions (token, user_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (row[0], row[1], c_ep, u_ep),
            )
    users_conn.commit()

    # Rebuild notes.db tables without REFERENCES users(id) and with INTEGER epoch timestamps.
    notes_conn.execute("PRAGMA foreign_keys=OFF;")
    if has_user_fk:
        for tname, sql, cols in [
            ("folder_shares", _FOLDER_SHARES_TABLE_SQL, ["folder_id", "user_id", "created_at", "updated_at"]),
            ("note_shares", _NOTE_SHARES_TABLE_SQL, ["note_id", "user_id", "created_at", "updated_at"]),
            ("folders", _FOLDERS_TABLE_SQL, ["id", "name", "created_at", "updated_at", "owner_id"]),
            ("notes", _NOTES_TABLE_SQL, ["id", "filename", "path", "created_at", "updated_at", "folder_id", "owner_id"]),
        ]:
            if tname not in tables:
                continue
            info = notes_conn.execute(f"PRAGMA table_info({tname})").fetchall()
            existing_cols = [r[1] for r in info]
            idx = {n: i for i, n in enumerate(existing_cols)}
            old_rows = notes_conn.execute(f"SELECT {', '.join(existing_cols)} FROM {tname}").fetchall()
            tmp = f"{tname}_split_new"
            notes_conn.execute(f"DROP TABLE IF EXISTS {tmp}")
            notes_conn.execute(sql.replace(f"CREATE TABLE IF NOT EXISTS {tname}", f"CREATE TABLE {tmp}", 1))
            ph = ", ".join("?" for _ in cols)
            for r in old_rows:
                c_ep = _parse_epoch(r[idx["created_at"]]) if "created_at" in idx else None
                u_ep = _parse_epoch(r[idx["updated_at"]]) if "updated_at" in idx else None
                if c_ep is None and u_ep is not None:
                    c_ep = u_ep
                if u_ep is None and c_ep is not None:
                    u_ep = c_ep
                if c_ep is None:
                    c_ep = fallback_now
                if u_ep is None:
                    u_ep = c_ep
                vals = [
                    c_ep if c == "created_at" else (u_ep if c == "updated_at" else (r[idx[c]] if c in idx else None))
                    for c in cols
                ]
                notes_conn.execute(f"INSERT INTO {tmp} ({', '.join(cols)}) VALUES ({ph})", vals)
            notes_conn.execute(f"DROP TABLE {tname}")
            notes_conn.execute(f"ALTER TABLE {tmp} RENAME TO {tname}")

    if "sessions" in tables:
        notes_conn.execute("DROP TABLE sessions")
    if "users" in tables:
        notes_conn.execute("DROP TABLE users")
    notes_conn.commit()
    notes_conn.execute("PRAGMA foreign_keys=ON;")


def init_db() -> None:
    notes_dir = get_notes_dir()
    users_db_path = get_users_db_path()
    key = f"{notes_dir}|{users_db_path}"
    if key in _initialized_dirs:
        return
    with _init_lock:
        if key in _initialized_dirs:
            return
        notes_dir.mkdir(parents=True, exist_ok=True)
        users_db_path.parent.mkdir(parents=True, exist_ok=True)

        users_conn = sqlite3.connect(users_db_path, timeout=30.0)
        notes_conn = sqlite3.connect(get_db_path(), timeout=30.0)
        try:
            # Initialize users.db (accounts & sessions)
            users_conn.execute("PRAGMA journal_mode=WAL;")
            users_conn.execute("PRAGMA foreign_keys=ON;")
            users_conn.execute(_USERS_TABLE_SQL)
            users_conn.execute(_SESSIONS_TABLE_SQL)
            users_conn.commit()

            # Initialize notes.db (folders, notes, and share links)
            notes_conn.execute("PRAGMA journal_mode=WAL;")
            notes_conn.execute("PRAGMA foreign_keys=ON;")
            notes_conn.execute(_FOLDERS_TABLE_SQL)
            notes_conn.execute(_NOTES_TABLE_SQL)
            notes_conn.execute(_NOTE_SHARES_TABLE_SQL)
            notes_conn.execute(_FOLDER_SHARES_TABLE_SQL)

            # In-place migrations for pre-existing databases
            note_cols = {
                row[1] for row in notes_conn.execute("PRAGMA table_info(notes)").fetchall()
            }
            if "folder_id" not in note_cols:
                notes_conn.execute(
                    "ALTER TABLE notes ADD COLUMN folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL"
                )
            if "owner_id" not in note_cols:
                notes_conn.execute("ALTER TABLE notes ADD COLUMN owner_id INTEGER")

            folder_cols = {
                row[1] for row in notes_conn.execute("PRAGMA table_info(folders)").fetchall()
            }
            if "owner_id" not in folder_cols:
                notes_conn.execute("ALTER TABLE folders ADD COLUMN owner_id INTEGER")

            notes_conn.commit()
            _migrate_combined_db_if_needed(notes_conn, users_conn)

            # Ensure all tables in both DBs have INTEGER epoch created_at & updated_at
            _rebuild_table_with_epoch_timestamps(
                users_conn, "users", _USERS_TABLE_SQL, ["id", "username", "password_hash", "created_at", "updated_at"]
            )
            _rebuild_table_with_epoch_timestamps(
                users_conn, "sessions", _SESSIONS_TABLE_SQL, ["token", "user_id", "created_at", "updated_at"]
            )
            _rebuild_table_with_epoch_timestamps(
                notes_conn, "folders", _FOLDERS_TABLE_SQL, ["id", "name", "created_at", "updated_at", "owner_id"]
            )
            _rebuild_table_with_epoch_timestamps(
                notes_conn, "notes", _NOTES_TABLE_SQL, ["id", "filename", "path", "created_at", "updated_at", "folder_id", "owner_id"]
            )
            _rebuild_table_with_epoch_timestamps(
                notes_conn, "note_shares", _NOTE_SHARES_TABLE_SQL, ["note_id", "user_id", "created_at", "updated_at"]
            )
            _rebuild_table_with_epoch_timestamps(
                notes_conn, "folder_shares", _FOLDER_SHARES_TABLE_SQL, ["folder_id", "user_id", "created_at", "updated_at"]
            )
        finally:
            notes_conn.close()
            users_conn.close()
        _initialized_dirs.add(key)


def open_db() -> sqlite3.Connection:
    init_db()
    conn = sqlite3.connect(get_db_path(), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def open_users_db() -> sqlite3.Connection:
    init_db()
    conn = sqlite3.connect(get_users_db_path(), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = open_db()
    return g.db


def get_users_db() -> sqlite3.Connection:
    if "users_db" not in g:
        g.users_db = open_users_db()
    return g.users_db


@app.teardown_appcontext
def close_db(_exc: BaseException | None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()
    uconn = g.pop("users_db", None)
    if uconn is not None:
        uconn.close()


def parse_note_id(raw_id: object) -> int:
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        raise AppError("Invalid note id", 400)
    return raw_id


def parse_folder_id(raw_id: object, *, allow_none: bool = False) -> int | None:
    if raw_id is None and allow_none:
        return None
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        raise AppError("Invalid folder id", 400)
    return raw_id


def validate_username(raw_username: object) -> str:
    if not isinstance(raw_username, str):
        raise AppError("Username must be a string", 400)
    username = raw_username.strip()
    if not _USERNAME_RE.match(username):
        raise AppError(
            "Username must be 3-32 characters (letters, numbers, _ or -)", 400
        )
    return username


def validate_password(raw_password: object) -> str:
    if not isinstance(raw_password, str):
        raise AppError("Password must be a string", 400)
    if len(raw_password) < MIN_PASSWORD_LEN or len(raw_password) > MAX_PASSWORD_LEN:
        raise AppError(
            f"Password must be between {MIN_PASSWORD_LEN} and {MAX_PASSWORD_LEN} characters",
            400,
        )
    return raw_password


def note_file_path(note_id: int) -> Path:
    if isinstance(note_id, bool) or not isinstance(note_id, int) or note_id <= 0:
        raise ValueError("Invalid note id")
    notes_dir = get_notes_dir()
    path = (notes_dir / f"{note_id}.md").resolve()
    if path.parent != notes_dir:
        raise ValueError("Resolved path escapes notes directory")
    return path


def atomic_write_text(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def image_file_path(username: str, filename: str) -> Path:
    if not re.match(r"^[a-zA-Z0-9_-]{1,64}$", username) or not _IMAGE_FILENAME_RE.match(filename):
        raise ValueError("Invalid image path")
    images_root = get_images_dir()
    user_dir = (images_root / username).resolve()
    if user_dir.parent != images_root:
        raise ValueError("Resolved user directory escapes images directory")
    path = (user_dir / filename).resolve()
    if path.parent != user_dir:
        raise ValueError("Resolved image path escapes user directory")
    return path


def detect_image_ext(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def safe_zip_folder_name(name: str, folder_id: int, used_lower: set[str]) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip().strip(".")
    if not cleaned:
        cleaned = f"folder-{folder_id}"
    candidate = cleaned
    counter = 2
    while candidate.lower() in used_lower:
        candidate = f"{cleaned} ({counter})"
        counter += 1
    used_lower.add(candidate.lower())
    return candidate


def safe_zip_name(
    filename: str, note_id: int, used_lower: set[str], folder_prefix: str = ""
) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", filename).strip().strip(".")
    if not cleaned:
        cleaned = f"note-{note_id}"

    if cleaned.lower().endswith(".md"):
        stem = cleaned[:-3].strip().rstrip(".") or f"note-{note_id}"
    else:
        stem = cleaned

    prefix = f"{folder_prefix}/" if folder_prefix else ""
    candidate = f"{prefix}{stem}.md"
    counter = 2
    while candidate.lower() in used_lower:
        candidate = f"{prefix}{stem} ({counter}).md"
        counter += 1

    used_lower.add(candidate.lower())
    return candidate


# --- Auth & Session Helpers (users.db) ---

def get_user_by_token(token: str | None) -> dict | None:
    if not token or not isinstance(token, str):
        return None
    with closing(open_users_db()) as udb:
        row = udb.execute(
            """
            SELECT u.id, u.username
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_user_by_username(username: str) -> dict | None:
    with closing(open_users_db()) as udb:
        row = udb.execute(
            "SELECT id, username FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_usernames_map(user_ids: set[int]) -> dict[int, str]:
    clean_ids = [uid for uid in user_ids if isinstance(uid, int)]
    if not clean_ids:
        return {}
    placeholders = ",".join("?" for _ in clean_ids)
    with closing(open_users_db()) as udb:
        rows = udb.execute(
            f"SELECT id, username FROM users WHERE id IN ({placeholders})",
            clean_ids,
        ).fetchall()
    return {row["id"]: row["username"] for row in rows}


def get_current_user() -> dict | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return get_user_by_token(token)


def create_session(udb: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    ts = now_epoch()
    udb.execute(
        "INSERT INTO sessions (token, user_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (token, user_id, ts, ts),
    )
    return token


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/",
    )


# --- Permission & Audience Helpers ---

def get_folder_audience(db: sqlite3.Connection, folder_id: int) -> set[int]:
    row = db.execute("SELECT owner_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
    if row is None:
        return set()
    audience: set[int] = set()
    if row["owner_id"] is not None:
        audience.add(row["owner_id"])
    for srow in db.execute(
        "SELECT user_id FROM folder_shares WHERE folder_id = ?", (folder_id,)
    ).fetchall():
        audience.add(srow["user_id"])
    return audience


def get_note_audience(db: sqlite3.Connection, note_id: int) -> set[int]:
    row = db.execute(
        "SELECT owner_id, folder_id FROM notes WHERE id = ?", (note_id,)
    ).fetchone()
    if row is None:
        return set()
    audience: set[int] = set()
    if row["owner_id"] is not None:
        audience.add(row["owner_id"])
    for srow in db.execute(
        "SELECT user_id FROM note_shares WHERE note_id = ?", (note_id,)
    ).fetchall():
        audience.add(srow["user_id"])
    if row["folder_id"] is not None:
        audience |= get_folder_audience(db, row["folder_id"])
    return audience


def can_access_folder(db: sqlite3.Connection, user_id: int, folder_id: int) -> bool:
    row = db.execute(
        """
        SELECT 1 FROM folders f
        WHERE f.id = ?
          AND (
              f.owner_id = ?
              OR EXISTS (
                  SELECT 1 FROM folder_shares fs
                  WHERE fs.folder_id = f.id AND fs.user_id = ?
              )
          )
        """,
        (folder_id, user_id, user_id),
    ).fetchone()
    return row is not None


def can_access_note(db: sqlite3.Connection, user_id: int, note_id: int) -> bool:
    row = db.execute(
        """
        SELECT 1 FROM notes n
        LEFT JOIN folders f ON f.id = n.folder_id
        WHERE n.id = ?
          AND (
              n.owner_id = ?
              OR EXISTS (
                  SELECT 1 FROM note_shares ns
                  WHERE ns.note_id = n.id AND ns.user_id = ?
              )
              OR (
                  n.folder_id IS NOT NULL
                  AND (
                      f.owner_id = ?
                      OR EXISTS (
                          SELECT 1 FROM folder_shares fs
                          WHERE fs.folder_id = n.folder_id AND fs.user_id = ?
                      )
                  )
              )
          )
        """,
        (note_id, user_id, user_id, user_id, user_id),
    ).fetchone()
    return row is not None


def format_folder_for_user(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    viewer_id: int,
    usernames: dict[int, str],
) -> dict:
    is_owner = row["owner_id"] == viewer_id
    share_count = db.execute(
        "SELECT COUNT(*) FROM folder_shares WHERE folder_id = ?", (row["id"],)
    ).fetchone()[0]
    return {
        "id": row["id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "owner_id": row["owner_id"],
        "owner_username": usernames.get(row["owner_id"]),
        "is_owner": is_owner,
        "shared": (not is_owner) or (share_count > 0),
        "share_count": share_count,
    }


def format_note_for_user(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    viewer_id: int,
    usernames: dict[int, str],
) -> dict:
    is_owner = row["owner_id"] == viewer_id
    share_count = db.execute(
        "SELECT COUNT(*) FROM note_shares WHERE note_id = ?", (row["id"],)
    ).fetchone()[0]
    folder_id = row["folder_id"]
    visible_folder_id = (
        folder_id
        if (folder_id is not None and can_access_folder(db, viewer_id, folder_id))
        else None
    )
    folder_shared = False
    if visible_folder_id is not None:
        f_share_count = db.execute(
            "SELECT COUNT(*) FROM folder_shares WHERE folder_id = ?", (visible_folder_id,)
        ).fetchone()[0]
        folder_shared = f_share_count > 0
    return {
        "id": row["id"],
        "filename": row["filename"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "folder_id": visible_folder_id,
        "owner_id": row["owner_id"],
        "owner_username": usernames.get(row["owner_id"]),
        "is_owner": is_owner,
        "shared": (not is_owner) or (share_count > 0) or folder_shared,
        "share_count": share_count,
    }


def _fetch_note_row(db: sqlite3.Connection, note_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id, filename, created_at, updated_at, folder_id, owner_id FROM notes WHERE id = ?",
        (note_id,),
    ).fetchone()


def _fetch_folder_row(db: sqlite3.Connection, folder_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id, name, created_at, updated_at, owner_id FROM folders WHERE id = ?",
        (folder_id,),
    ).fetchone()


# --- Domain Operations (User-Scoped) ---

def op_list_notes_and_folders(user_id: int) -> tuple[list[dict], list[dict]]:
    with closing(open_db()) as db:
        folder_rows = db.execute(
            """
            SELECT DISTINCT f.id, f.name, f.created_at, f.updated_at, f.owner_id
            FROM folders f
            LEFT JOIN folder_shares fs ON fs.folder_id = f.id
            WHERE f.owner_id = ? OR fs.user_id = ?
            ORDER BY LOWER(f.name) ASC, f.id ASC
            """,
            (user_id, user_id),
        ).fetchall()

        note_rows = db.execute(
            """
            SELECT DISTINCT n.id, n.filename, n.created_at, n.updated_at, n.folder_id, n.owner_id
            FROM notes n
            LEFT JOIN folders f ON f.id = n.folder_id
            LEFT JOIN note_shares ns ON ns.note_id = n.id
            LEFT JOIN folder_shares fs ON fs.folder_id = n.folder_id
            WHERE n.owner_id = ?
               OR ns.user_id = ?
               OR f.owner_id = ?
               OR fs.user_id = ?
            ORDER BY n.updated_at DESC, n.id DESC
            """,
            (user_id, user_id, user_id, user_id),
        ).fetchall()

        owner_ids = {r["owner_id"] for r in folder_rows if r["owner_id"] is not None} | {
            r["owner_id"] for r in note_rows if r["owner_id"] is not None
        }
        usernames = get_usernames_map(owner_ids)
        folders = [format_folder_for_user(db, r, user_id, usernames) for r in folder_rows]
        notes = [format_note_for_user(db, r, user_id, usernames) for r in note_rows]
    return notes, folders


def op_create_folder(user_id: int, name: object) -> tuple[dict, set[int]]:
    if not isinstance(name, str):
        raise AppError("name must be a string", 400)
    name = name.strip()
    if not name or len(name) > MAX_FILENAME_LEN:
        raise AppError("name must be between 1 and 255 characters", 400)

    ts = now_epoch()
    with closing(open_db()) as db:
        cursor = db.execute(
            "INSERT INTO folders (name, created_at, updated_at, owner_id) VALUES (?, ?, ?, ?)",
            (name, ts, ts, user_id),
        )
        folder_id = cursor.lastrowid
        db.commit()
        row = _fetch_folder_row(db, folder_id)
        usernames = get_usernames_map({user_id})
        folder = format_folder_for_user(db, row, user_id, usernames)
        audience = get_folder_audience(db, folder_id)
    return folder, audience


def op_rename_folder(user_id: int, raw_id: object, name: object) -> tuple[int, set[int]]:
    folder_id = parse_folder_id(raw_id)
    if not isinstance(name, str):
        raise AppError("name must be a string", 400)
    name = name.strip()
    if not name or len(name) > MAX_FILENAME_LEN:
        raise AppError("name must be between 1 and 255 characters", 400)

    with closing(open_db()) as db:
        row = db.execute(
            "SELECT id, owner_id FROM folders WHERE id = ?",
            (folder_id,),
        ).fetchone()
        if row is None:
            raise AppError("Folder not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the folder owner can rename this folder", 403)
        db.execute(
            "UPDATE folders SET name = ?, updated_at = ? WHERE id = ?",
            (name, now_epoch(), folder_id),
        )
        db.commit()
        audience = get_folder_audience(db, folder_id)
    return folder_id, audience


def op_create_note(
    user_id: int, filename: object, raw_folder_id: object = None
) -> tuple[int, set[int]]:
    if not isinstance(filename, str):
        raise AppError("filename must be a string", 400)
    filename = filename.strip()
    if not filename or len(filename) > MAX_FILENAME_LEN:
        raise AppError("filename must be between 1 and 255 characters", 400)

    folder_id = parse_folder_id(raw_folder_id, allow_none=True)

    ts = now_epoch()
    with closing(open_db()) as db:
        if folder_id is not None:
            if not can_access_folder(db, user_id, folder_id):
                raise AppError("Folder not found", 404)
        try:
            cursor = db.execute(
                "INSERT INTO notes (filename, path, created_at, updated_at, folder_id, owner_id) VALUES (?, '', ?, ?, ?, ?)",
                (filename, ts, ts, folder_id, user_id),
            )
            note_id = cursor.lastrowid
            file_path = note_file_path(note_id)
            db.execute("UPDATE notes SET path = ? WHERE id = ?", (str(file_path), note_id))
            atomic_write_text(file_path, "")
            db.commit()
        except Exception:
            db.rollback()
            raise
        audience = get_note_audience(db, note_id)
    return note_id, audience


def op_get_note(user_id: int, raw_id: object) -> dict:
    note_id = parse_note_id(raw_id)
    with closing(open_db()) as db:
        if not can_access_note(db, user_id, note_id):
            raise AppError("Note not found", 404)
        row = _fetch_note_row(db, note_id)
        if row is None:
            raise AppError("Note not found", 404)
        usernames = get_usernames_map({row["owner_id"]} if row["owner_id"] is not None else set())
        meta = format_note_for_user(db, row, user_id, usernames)

    file_path = note_file_path(note_id)
    try:
        content = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        content = ""

    return {**meta, "content": content}


def op_update_note(
    user_id: int, raw_id: object, content: object
) -> tuple[int, str, set[int]]:
    note_id = parse_note_id(raw_id)
    if not isinstance(content, str):
        raise AppError("content must be a string", 400)
    if len(content.encode("utf-8")) > MAX_NOTE_BYTES:
        raise AppError("Note exceeds maximum size limit", 413)

    with _get_note_lock(note_id):
        with closing(open_db()) as db:
            if not can_access_note(db, user_id, note_id):
                raise AppError("Note not found", 404)

            file_path = note_file_path(note_id)
            atomic_write_text(file_path, content)

            updated_at = now_epoch()
            db.execute(
                "UPDATE notes SET updated_at = ? WHERE id = ?",
                (updated_at, note_id),
            )
            db.commit()
            audience = get_note_audience(db, note_id)

        return note_id, content, audience


def op_rename_note(user_id: int, raw_id: object, filename: object) -> tuple[int, set[int]]:
    note_id = parse_note_id(raw_id)
    if not isinstance(filename, str):
        raise AppError("filename must be a string", 400)
    filename = filename.strip()
    if not filename or len(filename) > MAX_FILENAME_LEN:
        raise AppError("filename must be between 1 and 255 characters", 400)

    with _get_note_lock(note_id):
        with closing(open_db()) as db:
            if not can_access_note(db, user_id, note_id):
                raise AppError("Note not found", 404)

            db.execute(
                "UPDATE notes SET filename = ?, updated_at = ? WHERE id = ?",
                (filename, now_epoch(), note_id),
            )
            db.commit()
            audience = get_note_audience(db, note_id)

        return note_id, audience


def op_move_note(
    user_id: int, raw_id: object, raw_folder_id: object
) -> tuple[int, set[int], set[int]]:
    note_id = parse_note_id(raw_id)
    folder_id = parse_folder_id(raw_folder_id, allow_none=True)

    with _get_note_lock(note_id):
        with closing(open_db()) as db:
            row = db.execute(
                "SELECT id, owner_id, folder_id FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            if row is None or not can_access_note(db, user_id, note_id):
                raise AppError("Note not found", 404)
            if row["owner_id"] != user_id:
                raise AppError("Only the note owner can move this note", 403)
            if folder_id is not None and not can_access_folder(db, user_id, folder_id):
                raise AppError("Folder not found", 404)

            old_audience = get_note_audience(db, note_id)
            db.execute(
                "UPDATE notes SET folder_id = ?, updated_at = ? WHERE id = ?",
                (folder_id, now_epoch(), note_id),
            )
            db.commit()
            new_audience = get_note_audience(db, note_id)

        return note_id, old_audience, new_audience


def op_delete_note(user_id: int, raw_id: object) -> tuple[dict, set[int]]:
    note_id = parse_note_id(raw_id)

    with _get_note_lock(note_id):
        with closing(open_db()) as db:
            row = db.execute(
                """
                SELECT n.id, n.owner_id, f.owner_id AS folder_owner_id
                FROM notes n
                LEFT JOIN folders f ON f.id = n.folder_id
                WHERE n.id = ?
                """,
                (note_id,),
            ).fetchone()
            if row is None or not can_access_note(db, user_id, note_id):
                raise AppError("Note not found", 404)
            if row["owner_id"] != user_id and row["folder_owner_id"] != user_id:
                raise AppError("Only the note owner can delete this note", 403)

            audience = get_note_audience(db, note_id)
            db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            db.commit()

        file_path = note_file_path(note_id)
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass

        return {"id": note_id}, audience


def op_delete_folder(
    user_id: int, raw_id: object, delete_notes: bool = False
) -> tuple[dict, set[int]]:
    folder_id = parse_folder_id(raw_id)
    deleted_note_ids: list[int] = []

    with closing(open_db()) as db:
        row = db.execute(
            "SELECT id, owner_id FROM folders WHERE id = ?",
            (folder_id,),
        ).fetchone()
        if row is None or not can_access_folder(db, user_id, folder_id):
            raise AppError("Folder not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the folder owner can delete this folder", 403)

        audience = get_folder_audience(db, folder_id)
        note_rows = db.execute(
            "SELECT id FROM notes WHERE folder_id = ?",
            (folder_id,),
        ).fetchall()
        for nr in note_rows:
            audience |= get_note_audience(db, nr["id"])

        if delete_notes:
            deleted_note_ids = [r["id"] for r in note_rows]
            db.execute("DELETE FROM notes WHERE folder_id = ?", (folder_id,))
        else:
            db.execute("UPDATE notes SET folder_id = NULL WHERE folder_id = ?", (folder_id,))

        db.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        db.commit()

    for note_id in deleted_note_ids:
        with _get_note_lock(note_id):
            try:
                note_file_path(note_id).unlink(missing_ok=True)
            except OSError:
                pass

    return {"id": folder_id, "deleted_note_ids": deleted_note_ids}, audience


# --- Sharing Operations ---

def _users_list_from_ids(user_ids: list[int]) -> list[dict]:
    umap = get_usernames_map(set(user_ids))
    users = [{"id": uid, "username": uname} for uid, uname in umap.items()]
    users.sort(key=lambda u: u["username"].lower())
    return users


def op_get_note_shares(user_id: int, raw_id: object) -> dict:
    note_id = parse_note_id(raw_id)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM notes WHERE id = ?", (note_id,)).fetchone()
        if row is None or not can_access_note(db, user_id, note_id):
            raise AppError("Note not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the note owner can manage sharing", 403)
        shared_ids = [
            r["user_id"]
            for r in db.execute(
                "SELECT user_id FROM note_shares WHERE note_id = ?", (note_id,)
            ).fetchall()
        ]
    return {"note_id": note_id, "users": _users_list_from_ids(shared_ids)}


def op_share_note(user_id: int, raw_id: object, raw_username: object) -> tuple[dict, int]:
    note_id = parse_note_id(raw_id)
    target_username = validate_username(raw_username)
    target = get_user_by_username(target_username)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM notes WHERE id = ?", (note_id,)).fetchone()
        if row is None or not can_access_note(db, user_id, note_id):
            raise AppError("Note not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the note owner can share this note", 403)
        if target is None:
            raise AppError(f"User '{target_username}' not found", 404)
        if target["id"] == user_id:
            raise AppError("You already own this note", 400)
        ts = now_epoch()
        db.execute(
            "INSERT OR IGNORE INTO note_shares (note_id, user_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (note_id, target["id"], ts, ts),
        )
        db.commit()
    return op_get_note_shares(user_id, note_id), target["id"]


def op_unshare_note(user_id: int, raw_id: object, raw_username: object) -> tuple[dict, int, bool]:
    note_id = parse_note_id(raw_id)
    target_username = validate_username(raw_username)
    target = get_user_by_username(target_username)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM notes WHERE id = ?", (note_id,)).fetchone()
        if row is None or not can_access_note(db, user_id, note_id):
            raise AppError("Note not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the note owner can manage sharing", 403)
        if target is None:
            raise AppError(f"User '{target_username}' not found", 404)
        db.execute(
            "DELETE FROM note_shares WHERE note_id = ? AND user_id = ?",
            (note_id, target["id"]),
        )
        db.commit()
        still_has_access = can_access_note(db, target["id"], note_id)
    return op_get_note_shares(user_id, note_id), target["id"], still_has_access


def op_get_folder_shares(user_id: int, raw_id: object) -> dict:
    folder_id = parse_folder_id(raw_id)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None or not can_access_folder(db, user_id, folder_id):
            raise AppError("Folder not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the folder owner can manage sharing", 403)
        shared_ids = [
            r["user_id"]
            for r in db.execute(
                "SELECT user_id FROM folder_shares WHERE folder_id = ?", (folder_id,)
            ).fetchall()
        ]
    return {"folder_id": folder_id, "users": _users_list_from_ids(shared_ids)}


def op_share_folder(user_id: int, raw_id: object, raw_username: object) -> tuple[dict, int]:
    folder_id = parse_folder_id(raw_id)
    target_username = validate_username(raw_username)
    target = get_user_by_username(target_username)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None or not can_access_folder(db, user_id, folder_id):
            raise AppError("Folder not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the folder owner can share this folder", 403)
        if target is None:
            raise AppError(f"User '{target_username}' not found", 404)
        if target["id"] == user_id:
            raise AppError("You already own this folder", 400)
        ts = now_epoch()
        db.execute(
            "INSERT OR IGNORE INTO folder_shares (folder_id, user_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (folder_id, target["id"], ts, ts),
        )
        db.commit()
    return op_get_folder_shares(user_id, folder_id), target["id"]


def op_unshare_folder(user_id: int, raw_id: object, raw_username: object) -> tuple[dict, int]:
    folder_id = parse_folder_id(raw_id)
    target_username = validate_username(raw_username)
    target = get_user_by_username(target_username)
    with closing(open_db()) as db:
        row = db.execute("SELECT id, owner_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None or not can_access_folder(db, user_id, folder_id):
            raise AppError("Folder not found", 404)
        if row["owner_id"] != user_id:
            raise AppError("Only the folder owner can manage sharing", 403)
        if target is None:
            raise AppError(f"User '{target_username}' not found", 404)
        db.execute(
            "DELETE FROM folder_shares WHERE folder_id = ? AND user_id = ?",
            (folder_id, target["id"]),
        )
        db.commit()
    return op_get_folder_shares(user_id, folder_id), target["id"]


# --- Image Upload ---

def op_upload_image(
    username: str,
    raw_data: object,
    replace_filename: object = None,
) -> tuple[dict, bool]:
    if not isinstance(raw_data, str) or not raw_data:
        raise AppError("Image data must be a non-empty string", 400)

    match = _DATA_URL_RE.match(raw_data.strip())
    b64_payload = match.group(2) if match else raw_data.strip()
    try:
        raw_bytes = base64.b64decode(b64_payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AppError("Invalid base64 image data", 400) from exc

    if not raw_bytes:
        raise AppError("Image data is empty", 400)
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise AppError("Image exceeds maximum size limit (10 MB)", 413)

    ext = detect_image_ext(raw_bytes)
    if ext is None:
        raise AppError("Unsupported image format (use PNG, JPEG, GIF, or WebP)", 400)

    images_root = get_images_dir()
    user_dir = (images_root / username).resolve()
    if user_dir.parent != images_root:
        raise AppError("Invalid username", 400)
    user_dir.mkdir(parents=True, exist_ok=True)

    replaced = False
    if replace_filename is not None:
        if not isinstance(replace_filename, str) or not _IMAGE_FILENAME_RE.match(replace_filename):
            raise AppError("Invalid image filename", 400)
        filename = replace_filename
        file_path = image_file_path(username, filename)
        replaced = file_path.exists()
    else:
        filename = f"{uuid.uuid4().hex}{ext}"
        file_path = image_file_path(username, filename)

    atomic_write_bytes(file_path, raw_bytes)
    version = str(int(time.time() * 1000))
    return (
        {
            "username": username,
            "filename": filename,
            "url": f"/images/{username}/{filename}",
            "v": version,
        },
        replaced,
    )


# --- WebSocket Dispatch ---

def _build_note_event_for_viewer(event_type: str, note_id: int, viewer_id: int, content: str | None = None) -> dict:
    with closing(open_db()) as db:
        row = _fetch_note_row(db, note_id)
        if row is None:
            return {"type": "note_deleted", "id": note_id}
        usernames = get_usernames_map({row["owner_id"]} if row["owner_id"] is not None else set())
        meta = format_note_for_user(db, row, viewer_id, usernames)
    if content is not None:
        meta = {**meta, "content": content}
    return {"type": event_type, "note": meta}


def _build_folder_event_for_viewer(event_type: str, folder_id: int, viewer_id: int) -> dict:
    with closing(open_db()) as db:
        row = _fetch_folder_row(db, folder_id)
        if row is None:
            return {"type": "folder_deleted", "id": folder_id, "deleted_note_ids": []}
        usernames = get_usernames_map({row["owner_id"]} if row["owner_id"] is not None else set())
        meta = format_folder_for_user(db, row, viewer_id, usernames)
    return {"type": event_type, "folder": meta}


def handle_ws_message(client: WSClient, msg: dict) -> None:
    msg_type = msg.get("type")
    req_id = msg.get("req_id")
    uid = client.user_id

    def reply(payload: dict) -> None:
        if req_id is not None:
            payload = {**payload, "req_id": req_id}
        client.send_json(payload)

    try:
        if msg_type == "ping":
            reply({"type": "pong"})
        elif msg_type == "list_notes":
            notes, folders = op_list_notes_and_folders(uid)
            reply({"type": "notes_list", "notes": notes, "folders": folders})
        elif msg_type == "create_note":
            note_id, audience = op_create_note(uid, msg.get("filename"), msg.get("folder_id"))
            reply(_build_note_event_for_viewer("note_created", note_id, uid))
            broadcast_per_user(
                lambda v: _build_note_event_for_viewer("note_created", note_id, v),
                audience,
                exclude=client,
            )
        elif msg_type == "get_note":
            note = op_get_note(uid, msg.get("id"))
            reply({"type": "note_content", "note": note})
        elif msg_type == "update_note":
            note_id, content, audience = op_update_note(uid, msg.get("id"), msg.get("content"))
            reply(_build_note_event_for_viewer("note_saved", note_id, uid))
            broadcast_per_user(
                lambda v: _build_note_event_for_viewer("note_updated", note_id, v, content=content),
                audience,
                exclude=client,
            )
        elif msg_type == "rename_note":
            note_id, audience = op_rename_note(uid, msg.get("id"), msg.get("filename"))
            reply(_build_note_event_for_viewer("note_renamed", note_id, uid))
            broadcast_per_user(
                lambda v: _build_note_event_for_viewer("note_renamed", note_id, v),
                audience,
                exclude=client,
            )
        elif msg_type == "move_note":
            note_id, old_audience, new_audience = op_move_note(
                uid, msg.get("id"), msg.get("folder_id")
            )
            reply(_build_note_event_for_viewer("note_moved", note_id, uid))
            lost_access = old_audience - new_audience
            gained_access = new_audience - old_audience
            kept_access = old_audience & new_audience
            if lost_access:
                broadcast_to_users({"type": "note_deleted", "id": note_id}, lost_access, exclude=client)
            if gained_access:
                broadcast_per_user(
                    lambda v: _build_note_event_for_viewer("note_created", note_id, v),
                    gained_access,
                    exclude=client,
                )
            if kept_access:
                broadcast_per_user(
                    lambda v: _build_note_event_for_viewer("note_moved", note_id, v),
                    kept_access,
                    exclude=client,
                )
        elif msg_type == "create_folder":
            folder, audience = op_create_folder(uid, msg.get("name"))
            reply({"type": "folder_created", "folder": folder})
            broadcast_per_user(
                lambda v: _build_folder_event_for_viewer("folder_created", folder["id"], v),
                audience,
                exclude=client,
            )
        elif msg_type == "rename_folder":
            folder_id, audience = op_rename_folder(uid, msg.get("id"), msg.get("name"))
            reply(_build_folder_event_for_viewer("folder_renamed", folder_id, uid))
            broadcast_per_user(
                lambda v: _build_folder_event_for_viewer("folder_renamed", folder_id, v),
                audience,
                exclude=client,
            )
        elif msg_type == "delete_note":
            deleted, audience = op_delete_note(uid, msg.get("id"))
            reply({"type": "note_deleted", **deleted})
            broadcast_to_users({"type": "note_deleted", **deleted}, audience, exclude=client)
        elif msg_type == "delete_folder":
            deleted, audience = op_delete_folder(
                uid, msg.get("id"), bool(msg.get("delete_notes", False))
            )
            reply({"type": "folder_deleted", **deleted})
            broadcast_to_users({"type": "folder_deleted", **deleted}, audience, exclude=client)
        elif msg_type == "get_note_shares":
            reply({"type": "note_shares", **op_get_note_shares(uid, msg.get("id"))})
        elif msg_type == "share_note":
            shares, target_uid = op_share_note(uid, msg.get("id"), msg.get("username"))
            note_id = shares["note_id"]
            reply({"type": "note_shares", **shares})
            broadcast_to_users({"type": "sync_required"}, {uid, target_uid}, exclude=client)
            client.send_json(_build_note_event_for_viewer("note_renamed", note_id, uid))
        elif msg_type == "unshare_note":
            shares, target_uid, still_has_access = op_unshare_note(
                uid, msg.get("id"), msg.get("username")
            )
            note_id = shares["note_id"]
            reply({"type": "note_shares", **shares})
            if not still_has_access:
                broadcast_to_users({"type": "note_deleted", "id": note_id}, {target_uid})
            else:
                broadcast_to_users({"type": "sync_required"}, {target_uid})
            broadcast_to_users({"type": "sync_required"}, {uid}, exclude=client)
            client.send_json(_build_note_event_for_viewer("note_renamed", note_id, uid))
        elif msg_type == "get_folder_shares":
            reply({"type": "folder_shares", **op_get_folder_shares(uid, msg.get("id"))})
        elif msg_type == "share_folder":
            shares, target_uid = op_share_folder(uid, msg.get("id"), msg.get("username"))
            folder_id = shares["folder_id"]
            reply({"type": "folder_shares", **shares})
            broadcast_to_users({"type": "sync_required"}, {uid, target_uid}, exclude=client)
            client.send_json(_build_folder_event_for_viewer("folder_renamed", folder_id, uid))
        elif msg_type == "unshare_folder":
            shares, target_uid = op_unshare_folder(uid, msg.get("id"), msg.get("username"))
            folder_id = shares["folder_id"]
            reply({"type": "folder_shares", **shares})
            broadcast_to_users({"type": "sync_required"}, {uid, target_uid}, exclude=client)
            client.send_json(_build_folder_event_for_viewer("folder_renamed", folder_id, uid))
        elif msg_type == "upload_image":
            image, replaced = op_upload_image(
                client.username,
                msg.get("data"),
                msg.get("replace"),
            )
            reply({"type": "image_uploaded", "image": image})
            if replaced:
                # Notify all connected sessions (image URL is only visible to users who already have it in an accessible note)
                with _clients_lock:
                    all_uids = {c.user_id for c in _clients}
                broadcast_to_users({"type": "image_updated", "image": image}, all_uids, exclude=client)
        else:
            reply({"type": "error", "error": f"Unknown message type: {msg_type}", "code": 400})
    except AppError as exc:
        reply({"type": "error", "error": exc.message, "code": exc.code})
    except Exception:
        app.logger.exception("WebSocket message handling failed")
        reply({"type": "error", "error": "Internal server error", "code": 500})


@sock.route("/ws")
def ws_endpoint(ws):
    user = get_current_user()
    if user is None:
        try:
            ws.send(json.dumps({"type": "error", "error": "Authentication required", "code": 401}))
        except Exception:
            pass
        return

    client = WSClient(ws, user["id"], user["username"])
    with _clients_lock:
        _clients.add(client)
    try:
        while True:
            raw = ws.receive()
            if raw is None:
                break
            if isinstance(raw, bytes):
                if len(raw) > MAX_WS_MESSAGE_BYTES:
                    client.send_json(
                        {
                            "type": "error",
                            "error": "Payload exceeds maximum size limit",
                            "code": 413,
                        }
                    )
                    continue
                raw = raw.decode("utf-8", errors="replace")
            elif len(raw.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
                client.send_json(
                    {
                        "type": "error",
                        "error": "Payload exceeds maximum size limit",
                        "code": 413,
                    }
                )
                continue

            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                client.send_json(
                    {"type": "error", "error": "Invalid JSON message", "code": 400}
                )
                continue

            if not isinstance(msg, dict):
                client.send_json(
                    {"type": "error", "error": "Message must be a JSON object", "code": 400}
                )
                continue

            handle_ws_message(client, msg)
    except ConnectionClosed:
        pass
    finally:
        with _clients_lock:
            _clients.discard(client)


@app.errorhandler(413)
def handle_too_large(_err):
    return jsonify({"error": "Payload exceeds maximum size limit"}), 413


# --- HTTP Auth Routes ---

@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    user = get_current_user()
    if user is None:
        return jsonify({"user": None}), 401
    return jsonify({"user": user})


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    data = request.get_json(silent=True) or {}
    try:
        username = validate_username(data.get("username"))
        password = validate_password(data.get("password"))
    except AppError as exc:
        return jsonify({"error": exc.message}), exc.code

    pw_hash = generate_password_hash(password)
    ts = now_epoch()

    udb = get_users_db()
    existing_count = udb.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    try:
        cursor = udb.execute(
            "INSERT INTO users (username, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (username, pw_hash, ts, ts),
        )
        user_id = cursor.lastrowid
        token = create_session(udb, user_id)
        udb.commit()
    except sqlite3.IntegrityError:
        udb.rollback()
        return jsonify({"error": "Username is already taken"}), 409

    # Claim any legacy pre-multi-user notes/folders for the first registered user
    if existing_count == 0:
        ndb = get_db()
        ndb.execute("UPDATE folders SET owner_id = ? WHERE owner_id IS NULL", (user_id,))
        ndb.execute("UPDATE notes SET owner_id = ? WHERE owner_id IS NULL", (user_id,))
        ndb.commit()

    resp = make_response(jsonify({"user": {"id": user_id, "username": username}}), 201)
    set_session_cookie(resp, token)
    return resp


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    username_raw = data.get("username")
    password_raw = data.get("password")
    if not isinstance(username_raw, str) or not isinstance(password_raw, str):
        return jsonify({"error": "Username and password are required"}), 400

    username = username_raw.strip()
    udb = get_users_db()
    row = udb.execute(
        "SELECT id, username, password_hash FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    if row is None or not check_password_hash(row["password_hash"], password_raw):
        return jsonify({"error": "Invalid username or password"}), 401

    token = create_session(udb, row["id"])
    udb.commit()

    resp = make_response(
        jsonify({"user": {"id": row["id"], "username": row["username"]}}), 200
    )
    set_session_cookie(resp, token)
    return resp


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        udb = get_users_db()
        udb.execute("DELETE FROM sessions WHERE token = ?", (token,))
        udb.commit()
    resp = make_response(jsonify({"ok": True}), 200)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


# --- Static, Images & Export Routes ---

@app.route("/", methods=["GET"])
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/images/<username>/<filename>", methods=["GET"])
def serve_user_image(username: str, filename: str):
    if get_current_user() is None:
        abort(401)
    try:
        file_path = image_file_path(username, filename)
    except ValueError:
        abort(404)
    if not file_path.is_file():
        abort(404)
    try:
        with file_path.open("rb") as handle:
            detected_ext = detect_image_ext(handle.read(16))
    except OSError:
        abort(404)
    mimetype = _IMAGE_MIMES.get(
        detected_ext or file_path.suffix.lower(), "application/octet-stream"
    )
    response = send_file(file_path, mimetype=mimetype)
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/api/export", methods=["GET"])
def export_notes():
    user = get_current_user()
    if user is None:
        return jsonify({"error": "Authentication required"}), 401

    notes, folders = op_list_notes_and_folders(user["id"])

    spool = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)
    used_folders: set[str] = {"images"}
    folder_zip_names: dict[int, str] = {}
    for folder in folders:
        folder_zip_names[folder["id"]] = safe_zip_folder_name(
            folder["name"], folder["id"], used_folders
        )
    used_names: set[str] = set()
    referenced_images: set[tuple[str, str]] = set()

    with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for note in notes:
            file_path = note_file_path(note["id"])
            try:
                content_bytes = file_path.read_bytes()
            except FileNotFoundError:
                content_bytes = b""
            folder_prefix = folder_zip_names.get(note["folder_id"], "")
            arcname = safe_zip_name(
                note["filename"], note["id"], used_names, folder_prefix=folder_prefix
            )
            zf.writestr(arcname, content_bytes)
            for match in _LOCAL_IMG_MD_RE.finditer(content_bytes.decode("utf-8", errors="ignore")):
                referenced_images.add((match.group(1), match.group(2)))

        # Include all images uploaded by the current user, plus any local images referenced by their shared notes
        exported_images: set[str] = set()
        images_root = get_images_dir()
        own_dir = (images_root / user["username"]).resolve()
        if own_dir.is_dir() and own_dir.parent == images_root:
            for img_file in sorted(own_dir.iterdir(), key=lambda p: p.name):
                if not img_file.is_file() or not _IMAGE_FILENAME_RE.match(img_file.name):
                    continue
                arc = f"images/{user['username']}/{img_file.name}"
                try:
                    zf.writestr(arc, img_file.read_bytes())
                    exported_images.add(arc.lower())
                except OSError:
                    continue

        for img_user, img_name in sorted(referenced_images):
            arc = f"images/{img_user}/{img_name}"
            if arc.lower() in exported_images:
                continue
            try:
                img_path = image_file_path(img_user, img_name)
                if img_path.is_file():
                    zf.writestr(arc, img_path.read_bytes())
                    exported_images.add(arc.lower())
            except (ValueError, OSError):
                continue

    spool.seek(0)
    return send_file(
        spool,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{user['username']}-notes.zip",
    )


if __name__ == "__main__":
    init_db()
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
