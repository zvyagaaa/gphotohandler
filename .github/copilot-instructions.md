# gphotohandler — Project Guidelines

A Python 3.10+ Tkinter GUI app that downloads a Google Photos library using a reverse-engineered batchexecute API (`gpwc`). No official Google API — all auth is cookie-based from a real browser session.

## Architecture

| File | Role |
|------|------|
| `auth.py` | Playwright browser login → `~/.gphotohandler/cookies.txt` (Netscape format) |
| `client.py` | Enumerate library/albums via `gpwc.Client`; yields `MediaItem` / `Album` dataclasses. Also holds the write side: `move_to_trash()`, `media_in_trash()` |
| `downloader.py` | Producer-consumer download pipeline; verification; dedup via `.gphoto_manifest.json`; optional trash-after-verify |
| `main.py` | Tkinter `App(tk.Tk)` — all UI; polls `progress_queue` every 200 ms |
| `applog.py` | On-disk run log (`~/.gphotohandler/gphotohandler.log`, rotating); `_log_line()` mirrors into it, `install_hooks()` catches thread/main-thread exceptions |

Config and cookies are stored under `~/.gphotohandler/`. No environment variables.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
python main.py
```

## Threading Model

- **Main thread**: Tkinter event loop only — never block it.
- **Auth / album fetch / download job**: Daemon threads; results surfaced via callbacks or `progress_queue`.
- **Inside `run_download_job`**: one producer thread (enumeration) plus `workers` download threads (1–6) share an `item_queue`; the producer puts one `_SENTINEL` per worker so all of them stop. Each worker owns its `requests.Session` (sessions are not thread-safe).
- **Shared job state is guarded**: counters live in a dict behind `counters_lock` (`bump()` / `snap()`), manifest writes are snapshotted under `manifest_lock`, the trash buffer and every trash call are serialised by `trash_lock`, and the resume bookmark by `state_lock`. Never mutate counters with `+=` directly.
- **Cancellation**: check `cancel_event.is_set()` in all loops; never use `thread.kill()`.
- **UI updates from threads**: always use `self.after(0, callback)`, never direct widget writes.

## Key Conventions

- **Progress messages** are dicts on `progress_queue`: `"dl"`, `"trash"`, `"enum_done"`, `"enum_error"`, `"done"`.
- **Deduplication** tracks `media_key` (not filename) in `.gphoto_manifest.json`; use `_unique_path()` to resolve collisions. Entry shape: `{"path", "size", "sha256", "verified", "deleted", "deleted_at"}`; load tolerates legacy plain-string entries.
- **Deletion is destructive and must stay gated** — never call `move_to_trash()` without a passing `verify_file()` + empty `deletion_blocker()`. Photos require a match against the API-reported size; trash writes are always confirmed via `media_in_trash()` (GetItemInfo → `trash_timestamp`), because `MoveToTrash` returns an empty body on success.
- **Downloads go to `<name>.part`** and are `Path.replace()`d only after the stream ends, so an interrupted run never leaves a file that looks complete.
- **Never measure speed with `iter_content()`** — a blocking read returns only when the whole chunk has arrived, so a trickle looks like one healthy read. `_consume_stream()` uses `raw.read1()` and checks KB/s per chunk; `DownloadTooSlow` is raised and `_download_to_file()` must not fall back to another URL on it.
- **Space is checked per file** in the job loop (`_free_space()`, `_SPACE_HEADROOM`), not only at start: a full disk otherwise yields files that look like network errors.
- **Download URLs**: photos → `base_url + "=d"`, videos → `base_url + "=dv"`.
- **Date sub-directory**: `YYYY/YYYY-MM/` computed by `_date_subdir()` from epoch seconds.
- **Timestamp normalization**: call `_to_seconds()` before any epoch math — the API returns milliseconds when value > 10¹².
- **Batch filename resolution**: `_fetch_filenames()` sends 50 keys per call; fall back to `media_key + extension` on failure.
- **Private helpers**: prefix with `_`; constants in `UPPER_CASE` at module top.
- **Exception handling**: bare `except Exception` in thread bodies is intentional (marked `# noqa: BLE001`); surface to caller via callback or queue message.

## Common Pitfalls

- **Re-login**: cookies expire in ~3–6 months; `RuntimeError` from `_make_client()` usually means expired cookies, not a code bug.
- **Playwright headless**: `headless=False` is required — Google blocks headless Chrome for auth.
- **`systemd-inhibit` availability**: `_start_inhibit()` in `main.py` is non-critical; skip gracefully on non-Linux systems.
- **No test suite**: verify changes manually by running the app; focus on thread safety and queue message contracts.
