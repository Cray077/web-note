# Database Schema

## Engine & Configuration

- **Engine:** SQLite 3 via Python's built-in `sqlite3` module (`app.py`), split cleanly across **two** database files in `<NOTES_DIR>` (default `/var/notes`, or `.\data` locally via `run.bat`):
  - **`<NOTES_DIR>/users.db`** (`get_users_db_path()`): Stores user accounts (`users`) and active sessions (`sessions`).
  - **`<NOTES_DIR>/notes.db`** (`get_db_path()`): Stores folders (`folders`), note metadata (`notes`), and share permissions (`note_shares`, `folder_shares`).
- **Timestamps:** Every table in both databases stores `created_at` and `updated_at` as **Unix epoch seconds (`INTEGER NOT NULL`)** produced by `now_epoch()` (`int(time.time())`).
- **Journal mode & foreign keys:** `PRAGMA journal_mode=WAL;` set during `init_db()` and `PRAGMA foreign_keys=ON;` enabled on connections (`open_users_db()` and `open_db()`).
- **Lock timeout:** `timeout=30.0` seconds on all connections.
- **In-place migrations:** `init_db()` creates all tables idempotently, migrates any pre-split combined `notes.db` into `users.db` + `notes.db`, and automatically upgrades any legacy `TEXT` ISO-8601 timestamp columns to `INTEGER` Unix epoch seconds (`created_at` and `updated_at`) without losing data. The first user to register automatically claims any legacy notes/folders with `owner_id IS NULL`.

---

## `users.db` Tables

### `users`

```sql
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);
```

### `sessions`

```sql
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
```

---

## `notes.db` Tables

### `folders`

```sql
CREATE TABLE IF NOT EXISTS folders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    owner_id   INTEGER
);
```

### `notes`

```sql
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    filename   TEXT NOT NULL,
    path       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    folder_id  INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    owner_id   INTEGER
);
```

Note content never lives in SQLite — every note body is stored as a UTF-8 `.md` file at `<NOTES_DIR>/<id>.md` resolved exclusively by `note_file_path(note_id)`.

### `note_shares`

```sql
CREATE TABLE IF NOT EXISTS note_shares (
    note_id    INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (note_id, user_id)
);
```

### `folder_shares`

```sql
CREATE TABLE IF NOT EXISTS folder_shares (
    folder_id  INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (folder_id, user_id)
);
```
