# web-note

A minimal, self-hosted Markdown notes web application inspired by lightweight desktop text editors like Notepad++. Built with a single-file Flask backend, a zero-build vanilla JS/CSS frontend, plain UTF-8 `.md` files on disk, and a single-table SQLite index — designed to run comfortably on a low-resource server (1 CPU core / 1 GB RAM VPS).

## Features

- **User accounts & private workspaces:** Built-in username/password registration and login backed by salted password hashes (`werkzeug.security`) and server-side `HttpOnly` session cookies in SQLite. Each user only sees their own notes, folders, and images — unless explicitly shared.
- **Note & folder sharing with real-time collaboration:** Share any note or entire folder with specific usernames via the sidebar Share modal. Shared items appear live in the recipient's **"Shared with me"** section, support live collaborative editing over WebSocket, and revoke immediately when unshared.
- **Real-time live updates (WebSocket):** All note, folder, and share operations run over an authenticated persistent WebSocket (`/ws`). Broadcasts are strictly scoped to users who own or have shared access to the affected note/folder.
- **Plain Markdown storage:** Notes are saved atomically as standard UTF-8 GFM `.md` files (`<NOTES_DIR>/<id>.md`), indexed by a lightweight SQLite database (`notes.db` in WAL mode).
- **Multi-tab workspace:** Open multiple notes simultaneously with instant tab switching, independent Undo/Redo history, preserved cursor and scroll positions, `×` / middle-click tab closing (keeps the note in the sidebar and on disk), and `localStorage` tab persistence.
- **Two-way split editor & editable live preview:**
  - **Markdown source (CodeMirror 5):** Line numbers, line wrapping, smart list/quote continuation on `Enter`, 2-space `Tab`/`Shift+Tab` indent/outdent, selective bracket/backtick auto-closing, formatting shortcuts (`Ctrl/Cmd+B`, `I`, `K`), and paste-URL-over-selection linking.
  - **Editable live preview:** Live XSS-sanitized HTML rendering (`marked` + `DOMPurify`) with direct `contenteditable` editing synced back to clean GFM via `Turndown`, plus clickable task-list checkboxes.
- **`/` slash command menu:** Available in both the source editor and the live preview for inserting headings (`H1`–`H3`), bullet/numbered/task lists, quotes, code blocks, tables, dividers, links, and images.
- **Image upload & in-preview editing:** Upload images via `/image`, clipboard paste (`Ctrl/Cmd+V`), or drag-and-drop (stored per logged-in user under `user-images/<username>/`, served at `/images/<username>/<file>`). Hover any image in the live preview to drag-resize, flip (horizontal/vertical), rotate (±90°), or open the built-in canvas editor to resize, transform, and add freehand scribbles — saved atomically and synced live to connected clients.
- **Interactive typed tables:** Add rows and columns directly in the live preview with `+` buttons, navigate cells with `Tab` / `Enter`, and assign per-column types (**Text**, **Number**, **Currency**, **Checkbox**, **Date**).
- **Responsive collapsible layout:** Independent **Hide/Show sidebar**, **Hide/Show editor**, and **Hide/Show preview** controls on desktop (`>= 900px`), and single-pane **Edit / Preview** switching on smaller screens.
- **Sidebar folders, folding, search, inline rename, delete, autosave & export:** Organize notes into folders (`+ Folder`, `+` inside any folder, or drag-and-drop notes into/out of folders), fold/unfold individual folders or all folders at once (persisted in `localStorage`), filter with instant client-side search, rename notes or folders inline (`✎` or double-click), delete notes or folders from the sidebar (with confirmation; closing a tab via `×` never deletes the note), autosave (`350ms` debounce / `1000ms` max-wait) with `pagehide` unload flush, and export all notes (preserving folder structure) plus uploaded images as `.zip`.
- **Zero-build & self-contained:** No Node.js, npm, bundler, or external CDN requests. All frontend dependencies are pinned and vendored locally under `static/vendor/`.

## Tech Stack

| Layer | Technology | Purpose |
| --- | --- | --- |
| Backend | Python 3.10+, Flask (`flask>=3.0,<4.0`), `flask-sock>=0.7,<1.0` | WebSocket live sync (`/ws`), static file serving, atomic file I/O, `.zip` export |
| Production WSGI | Gunicorn (`gunicorn>=22.0,<24.0`) | Single-worker threaded WSGI server (`-w 1 -k gthread --threads 64`) behind a reverse proxy |
| Metadata Index | SQLite (`sqlite3` stdlib, WAL mode) | Lightweight `notes` metadata table (`id`, `filename`, `path`, `updated_at`) |
| Frontend | Single-file HTML / CSS / vanilla JS | Entire SPA in `static/index.html` with zero build step |
| Vendored Libraries | CodeMirror `5.65.16`, `marked 18.2.1`, `DOMPurify 3.4.18`, `turndown 7.2.5`, `turndown-plugin-gfm 1.0.2` | Markdown editing, rendering, sanitization, and HTML → Markdown sync |

## Quick Start

### Prerequisites

- **Python 3.10+**
- No Node.js or frontend build tools required.

### Linux / macOS

```bash
git clone https://github.com/Cray077/web-note.git
cd web-note
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
NOTES_DIR=./data PORT=8000 .venv/bin/python app.py
```

### Windows (PowerShell)

> Note: `gunicorn` is Unix-only, so install `flask` and `flask-sock` directly for local Windows development.

```powershell
git clone https://github.com/Cray077/web-note.git
cd web-note
python -m venv .venv
.venv\Scripts\python -m pip install flask flask-sock
.\run.bat
```

(`run.bat` automatically activates `.venv\Scripts\python.exe` and defaults to `NOTES_DIR=.\data`, `IMAGES_DIR=.\user-images`, and `PORT=8000`.)

Open `http://127.0.0.1:8000` in your browser.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `NOTES_DIR` | `/var/notes` | Directory storing `users.db` (accounts & sessions), `notes.db` (notes, folders, shares), and `<id>.md` files |
| `IMAGES_DIR` | `./user-images` | Directory storing uploaded images organized per user (`<IMAGES_DIR>/<username>/<file>`) |
| `PORT` | `8000` | Port used when running `python app.py` directly (ignored by Gunicorn, which uses `-b`) |

## Production Deployment

Example setup for a Linux VPS behind [Caddy](https://caddyserver.com/):

1. Create and assign ownership of the notes directory:
   ```bash
   sudo mkdir -p /var/notes && sudo chown <app-user> /var/notes
   ```
2. Install dependencies into a virtual environment:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
3. Run the app with Gunicorn (recommended under `systemd`, using `-w 1` so all connected WebSocket clients share the same process for live broadcasts):
   ```bash
   .venv/bin/gunicorn -w 1 -k gthread --threads 64 -b 127.0.0.1:8000 app:app
   ```
4. Proxy `127.0.0.1:8000` over HTTPS with Caddy (Caddy proxies WebSocket upgrades automatically via `reverse_proxy 127.0.0.1:8000`).

> **Security note:** Serve `web-note` over HTTPS in production (e.g. behind Caddy) so `HttpOnly` session cookies and login credentials are encrypted in transit. If you want to restrict who can create accounts, place registration behind a VPN or reverse-proxy access rule.

> **Backups:** Back up your `NOTES_DIR` directory periodically. Because SQLite runs in WAL mode, use `sqlite3 /var/notes/notes.db ".backup '/path/to/backup.db'"` or copy `notes.db`, `notes.db-wal`, and `notes.db-shm` together alongside all `*.md` files.

## Keyboard Shortcuts & Slash Commands

| Action | Shortcut / Trigger |
| --- | --- |
| Bold | `Ctrl/Cmd + B` |
| Italic | `Ctrl/Cmd + I` |
| Insert link | `Ctrl/Cmd + K` (or paste a URL over selected text in the editor) |
| Open link in preview | `Click` (use `Alt + Click` to place caret and edit link text) |
| Indent / outdent | `Tab` / `Shift + Tab` |
| Insert block menu | Type `/` at line start or after whitespace |
| Navigate table cells (preview) | `Tab` / `Shift + Tab` / `Enter` |

## Endpoints & WebSocket Protocol

### HTTP Endpoints

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/` | Serve the web application (`static/index.html`) |
| `POST` | `/api/auth/register` | Create a user account (`{"username", "password"}`) and start a session |
| `POST` | `/api/auth/login` | Sign in (`{"username", "password"}`) and set `HttpOnly` session cookie |
| `POST` | `/api/auth/logout` | Revoke the current session and clear cookie |
| `GET` | `/api/auth/me` | Return the currently authenticated user (or `401`) |
| `GET` | `/images/<username>/<filename>` | Serve an uploaded user image (`PNG`, `JPEG`, `GIF`, `WebP`; requires auth) |
| `GET` | `/api/export` | Download the signed-in user's accessible notes and images as `<username>-notes.zip` |

### WebSocket (`/ws`)

Requires an authenticated session cookie. All note, folder, share, and image operations run as JSON messages over `/ws` with broadcasts scoped strictly to authorized users:

| Direction | Message `type` | Description |
| --- | --- | --- |
| Client → Server | `list_notes` | Request owned and shared notes and folders (`notes_list` reply) |
| Client → Server | `create_note` | Create a note (`{"filename": "...", "folder_id": null}`); replies and broadcasts `note_created` |
| Client → Server | `get_note` | Fetch accessible note metadata and Markdown content (`note_content` reply) |
| Client → Server | `update_note` | Atomically save Markdown content (max 5 MB); replies `note_saved` and broadcasts `note_updated` |
| Client → Server | `rename_note` | Rename an accessible note (`{"id": 5, "filename": "..."}`); replies and broadcasts `note_renamed` |
| Client → Server | `move_note` | Move an owned note into a folder or back to root (`{"id": 5, "folder_id": 2 \| null}`) |
| Client → Server | `delete_note` | Permanently delete a note (owner / folder owner only); broadcasts `note_deleted` |
| Client → Server | `create_folder` / `rename_folder` / `delete_folder` | Create, rename (owner only), or delete (owner only) folders |
| Client → Server | `get_note_shares` / `share_note` / `unshare_note` | Manage per-user sharing on an owned note |
| Client → Server | `get_folder_shares` / `share_folder` / `unshare_folder` | Manage per-user sharing on an owned folder |
| Client → Server | `upload_image` | Upload or replace a base64 image in the user's folder (max 10 MB) |
| Client → Server | `ping` | Keepalive check (`pong` reply) |
| Server → Clients | `note_*` / `folder_*` / `image_updated` / `sync_required` | Scoped live updates pushed only to authorized connected users |

See [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md) for full message schemas, limits, and error formats.

## Project Structure

```text
web-note/
├── app.py                   # Single-file Flask backend, SQLite WAL setup, atomic writes, ZIP export
├── requirements.txt         # Python dependencies (flask, gunicorn)
├── static/
│   ├── index.html           # Complete single-page frontend (HTML, CSS, vanilla JS)
│   └── vendor/              # Locally vendored JS/CSS libraries (CodeMirror 5, marked, DOMPurify, Turndown)
├── docs/                    # Architecture, API, database schema, setup, and conventions docs
└── data/                    # (Gitignored) Local development notes directory when NOTES_DIR=./data
```

## Documentation

Detailed technical documentation lives in [`docs/`](docs/):

- [`docs/PROJECT_OVERVIEW.md`](docs/PROJECT_OVERVIEW.md) — Goals, capabilities, and design constraints
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System design, two-way editor/preview sync, and concurrency
- [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md) — Complete HTTP endpoint documentation
- [`docs/DATABASE_SCHEMA.md`](docs/DATABASE_SCHEMA.md) — SQLite schema and storage invariants
- [`docs/DEVELOPMENT_SETUP.md`](docs/DEVELOPMENT_SETUP.md) — Local development, deployment, and smoke tests
- [`docs/COMPONENTS.md`](docs/COMPONENTS.md) — Backend and frontend subsystem map
- [`docs/DEVELOPMENT_STATUS.md`](docs/DEVELOPMENT_STATUS.md) — Current status and known limitations

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE).
