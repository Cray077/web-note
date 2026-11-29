# API & WebSocket Reference

All endpoints are defined in `app.py`. Authentication uses server-side session tokens stored in SQLite (`sessions` table) and delivered via an `HttpOnly; SameSite=Lax` cookie (`webnote_session`). Note CRUD, folders, sharing, image uploads, and scoped real-time broadcasts run over `/ws` (which requires an authenticated session).

## Endpoint Summary

| Protocol / Method | Route | Handler (`app.py`) | Purpose |
| --- | --- | --- | --- |
| `GET` | `/` | `index` | Serve the single-page app (`static/index.html`) |
| `GET` | `/static/<path>` | Flask built-in | Serve vendored JS/CSS assets under `static/` |
| `POST` | `/api/auth/register` | `auth_register` | Create user account (salted password hash) and set session cookie |
| `POST` | `/api/auth/login` | `auth_login` | Verify username/password and set session cookie |
| `POST` | `/api/auth/logout` | `auth_logout` | Delete session row and clear cookie |
| `GET` | `/api/auth/me` | `auth_me` | Return current authenticated user (`401` if unauthenticated) |
| `WS` | `/ws` | `ws_endpoint` | Authenticated JSON WebSocket for user-scoped notes, folders, sharing & images |
| `GET` | `/images/<username>/<filename>` | `serve_user_image` | Serve an uploaded user image (requires auth) |
| `GET` | `/api/export` | `export_notes` | Download the signed-in user's accessible notes & images as `<username>-notes.zip` |

---

## Global Limits & Error Format

- **WebSocket message / request body limit:** `MAX_WS_MESSAGE_BYTES = 16 MiB`.
- **Note content limit:** `MAX_NOTE_BYTES = 5 * 1024 * 1024` (5 MB UTF-8 encoded).
- **Image upload limit:** `MAX_IMAGE_BYTES = 10 * 1024 * 1024` (10 MB decoded binary; PNG, JPEG, GIF, WebP verified by magic bytes).
- **Filename length limit:** `MAX_FILENAME_LEN = 255` characters after `.strip()`.
- **WebSocket keepalive:** `SOCK_SERVER_OPTIONS = {"ping_interval": 25}` sends WebSocket ping frames every 25 seconds.
- **Error response message (WebSocket):**
  ```json
  {"type": "error", "req_id": "4", "error": "<human-readable message>", "code": 400}
  ```
  (`req_id` is included whenever the client sent one in the request.)

---

## WebSocket Protocol (`WS /ws`)

All frames are UTF-8 JSON objects with a `"type"` field. Client requests may include an arbitrary `"req_id"` echoed back on the matching response. Unsolicited live broadcasts omit `"req_id"` and are pushed to all connected clients **except** the sender.

### `list_notes`

- **Client → Server:**
  ```json
  {"type": "list_notes", "req_id": "1"}
  ```
- **Server → Client (`notes_list`):**
  ```json
  {
    "type": "notes_list",
    "req_id": "1",
    "notes": [
      {"id": 4, "filename": "TODO", "created_at": 1795847100, "updated_at": 1795847157, "folder_id": 1}
    ],
    "folders": [
      {"id": 1, "name": "Work", "created_at": 1795847000, "updated_at": 1795847000}
    ]
  }
  ```

### `create_note`

- **Client → Server:**
  ```json
  {"type": "create_note", "req_id": "2", "filename": "Meeting Notes", "folder_id": 1}
  ```
  (`folder_id` is optional; omit or pass `null` for a root-level note.)
- **Validation:** `filename` must be a `str` whose trimmed length is `1..255` characters (`code: 400` otherwise). If `folder_id` is provided, it must reference an existing folder (`code: 404` otherwise).
- **Server → Sender (`note_created`):**
  ```json
  {
    "type": "note_created",
    "req_id": "2",
    "note": {"id": 5, "filename": "Meeting Notes", "updated_at": "2026-11-25T14:31:00.654321Z", "folder_id": 1}
  }
  ```
- **Server → Other Clients (live broadcast):**
  ```json
  {
    "type": "note_created",
    "note": {"id": 5, "filename": "Meeting Notes", "updated_at": "2026-11-25T14:31:00.654321Z", "folder_id": 1}
  }
  ```

### `get_note`

- **Client → Server:**
  ```json
  {"type": "get_note", "req_id": "3", "id": 5}
  ```
- **Server → Client (`note_content`):**
  ```json
  {
    "type": "note_content",
    "req_id": "3",
    "note": {
      "id": 5,
      "filename": "Meeting Notes",
      "updated_at": "2026-11-25T14:31:00.654321Z",
      "content": "# Agenda\n\n- [ ] Review docs\n"
    }
  }
  ```
- **Errors:** `code: 400` (`Invalid note id`), `code: 404` (`Note not found`). If `<id>.md` is missing on disk while the DB row exists, returns `content: ""`.

### `update_note`

Atomically replaces `<NOTES_DIR>/<id>.md` (temp file + `fsync` + `os.replace`, serialized per note ID via `_get_note_lock`), updates `notes.updated_at`, replies to the sender, and broadcasts the updated note content to all other connected clients.

- **Client → Server:**
  ```json
  {"type": "update_note", "req_id": "4", "id": 5, "content": "# Agenda\n\n- [x] Review docs\n"}
  ```
- **Server → Sender (`note_saved`):**
  ```json
  {
    "type": "note_saved",
    "req_id": "4",
    "note": {"id": 5, "filename": "Meeting Notes", "updated_at": "2026-11-25T14:32:12.000123Z"}
  }
  ```
- **Server → Other Clients (live broadcast):**
  ```json
  {
    "type": "note_updated",
    "note": {
      "id": 5,
      "filename": "Meeting Notes",
      "updated_at": "2026-11-25T14:32:12.000123Z",
      "content": "# Agenda\n\n- [x] Review docs\n"
    }
  }
  ```
- **Errors:** `code: 400` (`Invalid note id` / `content must be a string`), `code: 404` (`Note not found`), `code: 413` (`Note exceeds maximum size limit`).

### `rename_note`

Updates `notes.filename` in SQLite without touching `<NOTES_DIR>/<id>.md` on disk, replies to the sender, and broadcasts `note_renamed` to all other connected clients.

- **Client → Server:**
  ```json
  {"type": "rename_note", "req_id": "5", "id": 5, "filename": "Sprint Planning"}
  ```
- **Validation:** `id` must be a positive integer (`code: 400`), `filename` must be a `str` whose trimmed length is `1..255` characters (`code: 400`), and the note must exist (`code: 404`).
- **Server → Sender (`note_renamed`):**
  ```json
  {
    "type": "note_renamed",
    "req_id": "5",
    "note": {"id": 5, "filename": "Sprint Planning", "updated_at": "2026-11-25T14:32:12.000123Z"}
  }
  ```
- **Server → Other Clients (live broadcast):**
  ```json
  {
    "type": "note_renamed",
    "note": {"id": 5, "filename": "Sprint Planning", "updated_at": "2026-11-25T14:32:12.000123Z"}
  }
  ```

### `move_note`

Moves a note into a folder (`folder_id: <int>`) or back to the root level (`folder_id: null`) without touching `<NOTES_DIR>/<id>.md` on disk, replies `note_moved`, and broadcasts `note_moved` to all other clients.

- **Client → Server:** `{"type": "move_note", "req_id": "7", "id": 5, "folder_id": 1}`
- **Server → Sender & Other Clients (`note_moved`):** `{"type": "note_moved", "note": {"id": 5, "filename": "Sprint Planning", "updated_at": "...", "folder_id": 1}}`

### `create_folder`

Creates a folder in SQLite, replies `folder_created`, and broadcasts `folder_created` to all other clients.

- **Client → Server:** `{"type": "create_folder", "req_id": "8", "name": "Work"}`
- **Server → Sender & Other Clients (`folder_created`):** `{"type": "folder_created", "folder": {"id": 1, "name": "Work", "created_at": "..."}}`

### `rename_folder`

Renames a folder in SQLite, replies `folder_renamed`, and broadcasts `folder_renamed` to all other clients.

- **Client → Server:** `{"type": "rename_folder", "req_id": "9", "id": 1, "name": "Projects"}`
- **Server → Sender & Other Clients (`folder_renamed`):** `{"type": "folder_renamed", "folder": {"id": 1, "name": "Projects", "created_at": "..."}}`

### `delete_note`

Removes the note row from SQLite, unlinks `<NOTES_DIR>/<id>.md`, replies `note_deleted`, and broadcasts `note_deleted` to all other clients.

- **Client → Server:** `{"type": "delete_note", "req_id": "10", "id": 5}`
- **Server → Sender & Other Clients (`note_deleted`):** `{"type": "note_deleted", "id": 5}`
- **Errors:** `code: 400` (`Invalid note id`), `code: 404` (`Note not found`).

### `delete_folder`

Deletes a folder from SQLite. When `delete_notes` is `true`, also deletes all notes inside the folder (DB rows + `.md` files) and lists their IDs in `deleted_note_ids`; when `false` (default), unfiles those notes to root (`folder_id = NULL`). Replies `folder_deleted` and broadcasts `folder_deleted` to all other clients.

- **Client → Server:** `{"type": "delete_folder", "req_id": "11", "id": 1, "delete_notes": true}`
- **Server → Sender & Other Clients (`folder_deleted`):** `{"type": "folder_deleted", "id": 1, "deleted_note_ids": [5, 6]}`
- **Errors:** `code: 400` (`Invalid folder id`), `code: 404` (`Folder not found`).

### `get_note_shares` / `share_note` / `unshare_note`

Owner-only operations to list, add, or remove shared users on a note by `username`. Replies with `{"type": "note_shares", "note_id": <id>, "users": [{"id", "username"}]}`. Sharing sends `sync_required` to the target user; unsharing sends `note_deleted` if the target no longer has access via a shared folder.

### `get_folder_shares` / `share_folder` / `unshare_folder`

Owner-only operations to list, add, or remove shared users on a folder by `username`. Replies with `{"type": "folder_shares", "folder_id": <id>, "users": [{"id", "username"}]}` and sends `sync_required` to the target user so the shared folder and all notes inside it appear or disappear live.

### `upload_image`

Decodes a base64 image (or data URL), validates its magic bytes (`PNG`, `JPEG`, `GIF`, `WebP`) and 10 MB size limit, writes it atomically to `<IMAGES_DIR>/<username>/<filename>`, and replies with the image URL (`/images/<username>/<filename>`). When `replace` is provided for editing an existing local image, overwrites it atomically and broadcasts `image_updated` to all other connected clients.

- **Client → Server:**
  ```json
  {"type": "upload_image", "req_id": "6", "data": "data:image/png;base64,...", "username": "user1", "replace": "a1b2c3.png"}
  ```
- **Server → Sender (`image_uploaded`):**
  ```json
  {
    "type": "image_uploaded",
    "req_id": "6",
    "image": {"username": "user1", "filename": "a1b2c3.png", "url": "/images/user1/a1b2c3.png", "v": "1732546800123"}
  }
  ```
- **Server → Other Clients (on replace, live broadcast `image_updated`):**
  ```json
  {
    "type": "image_updated",
    "image": {"username": "user1", "filename": "a1b2c3.png", "url": "/images/user1/a1b2c3.png", "v": "1732546800123"}
  }
  ```
- **Errors:** `code: 400` (invalid username/filename/base64 or unsupported format), `code: 413` (`Image exceeds maximum size limit (10 MB)`).

### `ping`

- **Client → Server:** `{"type": "ping", "req_id": "p1"}`
- **Server → Client:** `{"type": "pong", "req_id": "p1"}`

---

## HTTP Endpoints

### `GET /`

Serves `static/index.html` (`200 OK`, `text/html; charset=utf-8`).

### `GET /images/<username>/<filename>`

Serves an uploaded image from `<IMAGES_DIR>/<username>/<filename>` after validating `username` (`^[a-zA-Z0-9_-]{1,64}$`), `filename` (`^[a-zA-Z0-9_-]{1,128}\.(png|jpg|jpeg|webp|gif)$`), and resolved directory containment. Sets `Cache-Control: no-cache` and sniffs magic bytes for `Content-Type`.

### `GET /api/export`

Streams a `ZIP_DEFLATED` archive containing every note in `notes.db` (ordered newest-first) plus all uploaded user images under `images/<username>/<filename>`, using a `SpooledTemporaryFile(max_size=10 MB)` buffer.

- **Archive member naming (`safe_zip_name()`):**
  - Replaces `[\\/:*?"<>|\x00-\x1f]` with `_`, trims whitespace and leading/trailing `.` characters (falls back to `note-<id>` if empty).
  - Appends `.md` without doubling `.md.md` when the display name already ends with `.md` (case-insensitive).
  - Deduplicates case-insensitive collisions with ` (2)`, ` (3)`, etc.
- **Response (`200 OK`):** `Content-Type: application/zip`, `Content-Disposition: attachment; filename=notes.zip`.
