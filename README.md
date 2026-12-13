# Google Photos Downloader

> **Fork note.** This repository is a modified copy of
> [hensenx/gphotohandler](https://github.com/hensenx/gphotohandler) (MIT licensed,
> all original copyrights stay with its authors). On top of upstream it adds a
> *verified delete* mode: once a file is downloaded and checked, the original can
> be moved to the Google Photos trash, and files that were already on disk are
> re-downloaded once so their SHA-256 can be compared with Google's copy before
> anything is removed. See
> [Optional: delete from Google Photos after a verified download](#optional-delete-from-google-photos-after-a-verified-download).

A desktop GUI app that downloads your entire Google Photos library to local storage — **no API key or Google Cloud project required**.

It uses a one-time browser login (Playwright) to authenticate, then talks directly to the same internal web API that the Google Photos website uses, giving access to your full library with original-quality files.

![Google Photos Downloader window, with the optional verified-delete block](docs/screenshot.png)

---

## Why this exists

Google removed the broad `photoslibrary.readonly` OAuth scope in March 2025, breaking every backup tool that relied on the official API. The only remaining official option (the Picker API) requires the user to manually click photos in a browser — useless for bulk backup.

This app works around the restriction by:
1. Using a **persistent Chromium session** (Playwright) to log in once, just like using the website normally
2. Calling the **undocumented batchexecute web API** (`gpwc` library) to enumerate your full library
3. Downloading each file at **original full resolution** directly from Google's CDN

---

## Features

- **Full library download** — all photos and videos, original quality
- **Album download** — browse and download specific albums
- **Date range filter** — narrow downloads to a specific date range
- **Media type filter** — photos only, videos only, or both
- **Smart deduplication** — skip-by-`media_key` manifest (not filename), so two different photos with the same name are never confused
- **Skip what is already on disk** — the manifest stores size and SHA-256 per item, so a truncated or corrupted file is re-downloaded while a complete one is skipped; files without a manifest entry are adopted when their size matches Google's
- **Optional verified delete** — after a download passes verification, the original can be moved to the Google Photos trash (see below)
- **Date-organised output** — files saved as `YYYY/YYYY-MM/filename` automatically
- **Resume support** — interrupted downloads pick up where they left off
- **Resume after a crash or a closed window too** — the last processed date is saved, so a restart lists the library from that point instead of re-walking 50k items
- **Pipelined** — downloading starts immediately while the library is still being enumerated
- **Parallel downloads** — 1 to 8 files at once (`parallel:` in the toolbar, default 3); the listing and the trash calls stay sequential
- **Switch account** — keep several Google accounts in one browser profile, pick one in the toolbar, and the destination folder's manifest is extended rather than replaced
- **Loop-safe listing** — stops when Google repeats a page or a `next_page_id`, so an exhausted library can never turn into an endless run
- **Sleep prevention** — blocks system sleep/idle via `systemd-inhibit` for the duration of the download
- **Clean cancellation** — cancel mid-job without leaving partial files
- **Stalled transfers are dropped** — a connection that trickles below 20 KB/s for a minute is abandoned instead of hanging for hours, and the file is retried on the next run
- **A full disk stops the run** — free space is checked before every file, so the backup is never filled with truncated images

---

## Requirements

- Python 3.10+
- A real Google account with photos
- Linux with systemd (tested on Manjaro/Arch; should work on any systemd distro)

> **macOS/Windows:** Playwright works on both, and `systemd-inhibit` is simply skipped on non-systemd systems. The rest of the app should work — untested.

---

## Installation

**Linux / macOS**
```bash
git clone https://github.com/hensenx/gphotohandler.git
cd gphotohandler
bash install.sh
```

**Windows**
```bat
git clone https://github.com/hensenx/gphotohandler.git
cd gphotohandler
install.bat
```

This creates a virtual environment at `~/gphotohandler-venv`, installs all Python dependencies, and downloads the Playwright Chromium browser automatically.

<details>
<summary>Manual setup (alternative)</summary>

```bash
python3 -m venv ~/gphotohandler-venv
source ~/gphotohandler-venv/bin/activate  # Windows: gphotohandler-venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```
</details>

---

## Running

**Linux / macOS**
```bash
./run.sh
```

**Windows**
```bat
run.bat
```

---

## First-time setup

1. Click **Login / Re-authenticate**
2. A Chromium browser window opens — sign into your Google account normally
3. Once you land on Google Photos, the window closes automatically
4. Status changes to **● Logged in** — you're ready

The session is saved to `~/.gphotohandler/` and reused on future runs. You only need to log in again if cookies expire (roughly every few months) or if you explicitly re-authenticate.

---

## Usage

| Setting | Description |
|---|---|
| **All Photos** | Downloads your entire library |
| **Specific Album** | Downloads one album — click *Refresh Albums* first to populate the dropdown |
| **Date from / to** | Optional `YYYY-MM-DD` range filter; leave blank for no limit |
| **Media type** | All / Photos only / Videos only |
| **Destination Folder** | Where files will be saved; organised into `YYYY/YYYY-MM/` subfolders automatically |

Hit **Start Download** — progress is shown live. Click **Cancel** to stop cleanly.

### Two Google accounts

**Switch account** opens Google's account chooser (`accounts.google.com/AddSession`)
even when a session is already active, so a second account is added to the same
Chromium profile instead of replacing the first. The toolbar then lists every
account Google reports for the saved cookies, and the chosen one is used for the
listing and for deletions. Google addresses them as `photos.google.com/u/0/`,
`/u/1/`, … and the app passes the same number as `account_index`.

Notes:

- the choice is stored in `~/.gphotohandler/accounts.json`; **Login /
  Re-authenticate** replaces the whole session, **Switch account** adds to it;
- a destination folder can serve several accounts: the manifest is keyed by
  `media_key`, so entries from both live side by side, existing files are
  adopted by size, and same-named files get a `_<hash>` suffix;
- `.gphoto_account.json` in the folder remembers which account last wrote there,
  and the log says so when it changes;
- the resume bookmark belongs to the account as well — switching accounts in one
  folder starts a fresh pass instead of continuing the other account's dates.

### Parallel downloads

The `parallel:` box next to *Cancel* sets how many files are transferred at the
same time (1–8, default 3). Only the transfers are parallel:

- the library listing stays sequential — one page at a time, with the guards
  described above;
- trash calls stay sequential and batched (50 per call), so an item can never
  be sent to the trash twice;
- the manifest and the resume bookmark are written under a lock, so two workers
  cannot corrupt them.

Google answers `403`/`429` when it has had enough. Every such answer is counted
— even when the fallback URL then succeeds — and after three of them the app
pauses for 30 seconds and halves the parallelism:

```
Google is throttling — pausing 30 s and reducing parallel downloads to 2
```

It never goes below one worker, and everything that failed is retried on the
next run.

### Resuming an interrupted run

The library listing is ordered by date, and `GetLibraryPageByTakenDate` accepts
a timestamp cursor, so the app only has to remember **the oldest date it has
fully processed**. That bookmark is written to `.gphoto_resume.json` every 25
items (and at the end of an interrupted run), then on the next start the listing
begins at that date and walks further back:

```
[14:02:11] Resuming from 2019-04-18 (21430 item(s) already processed)
```

Rules:

- the bookmark is tied to the selection (source, date range, media type); if you
  change any of them the bookmark is dropped and the run starts from the top;
- a clean finish deletes the bookmark, a cancel or a crash keeps it;
- files that fall on the boundary date are listed again and skipped through the
  manifest, so a resume can never duplicate work or lose items;
- album downloads do not use a bookmark (albums have no date cursor).

### Log file

Every line that appears in the window is also appended to
`~/.gphotohandler/gphotohandler.log` (5 MB, three rotated backups), so a crash
can still be diagnosed after the window is gone. The file additionally records:

- the parameters of each run — source, album, date range, media type, deletion
  flags, resume point, destination;
- a `run finished: …` line with all counters;
- uncaught exceptions from the UI and from worker threads, with tracebacks.

The **Open log** button next to *Cancel* opens the file in the default editor,
and the first line in the pane shows its path.

### Safety rails

| Rail | Value | What happens |
|---|---|---|
| Minimum transfer speed | 20 KB/s over a 60 s window | the file is dropped with `too slow`, nothing partial is kept |
| Per-file time cap | 1 hour | the transfer is aborted the same way |
| Read timeout | 60 s of silence | the request fails and the item is retried next run |
| Free-space floor | 200 MB | the run stops before writing |
| Per-file headroom | file size + 100 MB | the run stops instead of starting a file that cannot fit |
| Low-space warning | below 2 GB | one message in the log, work continues |
| Destination check | before every run | the folder must be creatable, with at least 200 MB free |

---

## Optional: delete from Google Photos after a verified download

Tick **Delete from Google Photos once a download is verified** to turn the
downloader into a move-off-Google tool: for every item saved locally, the app
first proves the local copy is intact and only then moves the original to the
Google Photos **trash** (recoverable for 30 days).

What "verified" means — Google never exposes a hash of the stored file, so
"compare the hash" always means *compute Google's side yourself*:

| Check | What it proves | Cost |
|---|---|---|
| `API size == local size` | the downloaded bytes match the size Google reports for that item | free |
| `Content-Length == local size` | the stream was not truncated | free |
| magic bytes / container | the file is a real JPEG/PNG/HEIC/MP4, not an HTML error page; content that contradicts its own extension (JPEG bytes in a `.HEIC`) is a rendition and never gets deleted | free |
| recorded SHA-256 == current SHA-256 | the local file is still the exact bytes that were downloaded and verified | free |
| local SHA-256 == SHA-256 of a fresh download | the local file **is** Google's copy, bit for bit | one extra download |

Files that are already on disk (from an earlier version, or found on disk
without a manifest entry) have no recorded hash, so they are **always**
re-downloaded once and compared by SHA-256 before anything is deleted — the
checkbox only extends that check to items downloaded in the same run.

Rules the app follows:

- Every failed check keeps the item on Google and logs the reason.
- Photos normally have to match the size Google reports. When the stored file
  was re-encoded or edited, the reported size describes a different rendition,
  so the app spends one extra download and lets the SHA-256 comparison decide
  (equal bytes = the local copy *is* what Google stores).
- If Google reports no size at all, the same hash comparison is required.
- A local file whose size differs from the size Google reports is treated as
  **stale**: older versions downloaded `=d`, which for a JPEG is a rendition a
  few hundred bytes smaller than the original (EXIF stripped). Such a file is
  re-downloaded once as `=d-I` over itself, verified, and only then deleted —
  `Repaired (fetched the original)` in the log. A marker in the manifest keeps
  this from repeating when the two sizes simply never agree.
- Videos are downloaded as a Google transcode (`=dv`), so the local file is
  **not** the original — deleting them is a separate opt-in checkbox.
- Deletion goes to the trash, never to permanent deletion.
- Three failed trash attempts in a row stop deletion for the run; downloads
  continue.
- Cancelling leaves every not-yet-trashed original on Google.
- `dest_dir/.gphoto_trash_log.txt` records what was trashed, when, and where
  the local copy lives.

Turning the option on for a library you already downloaded works too: every
existing file is re-downloaded once, compared by SHA-256 with Google's copy,
and only then trashed — so the first run of deletion mode is both a full
integrity audit of your backup and a byte-for-byte comparison, at the cost of
one extra pass over the library's traffic.

That first pass is slow and that is expected. The progress line tells the
phases apart, so a long run is not a hung run:

```
left 16366/37368 · eta ~8h 15m · 33.0/min · done 12000 · skip 9000 · cmp 9050 · del 8900 · err 2
```

- `left` — items not yet processed, `eta` and the rate are computed from the
  last two minutes of work, so they follow a slow phase instead of averaging it
  away with a fast start;
- `cmp` counts the extra downloads spent on SHA-256 comparison; it stops growing
  once files carry a recorded hash (every successful comparison is remembered in
  the manifest);
- if the listing stalls for more than 10 minutes the job aborts with a message
  instead of spinning forever, and every 15 seconds of silence is reported in
  the log.

---

## Output structure

```
/your/destination/
├── 2023/
│   ├── 2023-07/
│   │   ├── IMG_4821.jpg
│   │   └── VID_20230715.mp4
│   └── 2023-12/
│       └── IMG_9302.jpg
├── 2024/
│   └── 2024-01/
│       └── IMG_0001.jpg
├── .gphoto_manifest.json   ← media_key → {path, size, sha256, deleted}
│                              (resume/dedup + proof the file was verified)
└── .gphoto_resume.json     ← date bookmark of an unfinished run (deleted on success)
```

---

## How it works

```
Tkinter UI (main thread)
    └── threading.Thread
            ├── Playwright (headless=False on first run)
            │     └── persistent Chromium profile → cookies.txt
            └── gpwc batchexecute API (requests + cookies)
                  └── GetLibraryPageByTakenDate / GetAlbumPage (paginated)
                        └── GetBatchMediaInfo (filenames + original size)
                              └── GET base_url=d-I (original) / =dv → .part → verify
                                    └── MoveToTrash (optional, after verification)
                                          └── GetItemInfo → confirm trash_timestamp
```

- **Auth:** `auth.py` — Playwright opens a real browser, waits for login, saves cookies as Netscape `cookies.txt` to `~/.gphotohandler/`
- **Enumeration:** `client.py` — wraps [`gpwc`](https://github.com/xob0t/google_photos_web_client), paginates the library/album API, resolves filenames, original sizes and `dedup_key` via batch info calls
- **Download:** `downloader.py` — streams `base_url + "=d"` (photos) or `"=dv"` (videos) into a `.part` file, verifies it, manages the manifest, and (optionally) trashes verified originals in batches of 50
- **UI:** `main.py` — Tkinter GUI, `root.after()` progress polling, systemd-inhibit sleep prevention
- **Log:** `applog.py` — mirrors the pane into `~/.gphotohandler/gphotohandler.log`, captures uncaught exceptions and per-run parameters

---

## Download quality

| Type | URL suffix | Quality |
|---|---|---|
| Photo | `=d-I` | Original bytes — a HEIC original stays HEIC |
| Photo (fallback) | `=d` | Google's rendition: HEIC is transcoded to JPEG, sizes differ |
| Video | `=dv` | High-quality transcode (not always bit-for-bit original — depends on upload method) |

`=d` on a photo is the trap this fork fixes: for HEIC originals it silently
returns a **JPEG rendition** (verified: 1.5 MB JPEG instead of the 1.3 MB HEIC
the API reports), so older versions of this app saved JPEG bytes under `.heic`
names. `=d-I` returns the original container and the exact size the API reports.
Existing JPEG-in-HEIC files are detected by their content (not their extension)
and re-downloaded over themselves, so a re-run repairs such a backup.

Videos have no original URL on the thumbnail host — `=d` there returns a JPEG of
the first frame, not the video — so they keep using `=dv`.

---

## Known limitations

- **`gpwc` is reverse-engineered** — the batchexecute RPC IDs could change if Google redeploys. If enumeration silently returns zero items after a Google update, check for a [new release of gpwc](https://github.com/xob0t/google_photos_web_client).
- **Parallel downloads are a trade-off** — several files at once is much faster, but it is also the most likely way to attract rate-limiting or bot detection. The listing and the trash calls stay sequential; only the file transfers are parallel. Start at 3 and back off if you see repeated errors.
- **Session expiry** — cookies last a few months. If you get a connection error, click *Login / Re-authenticate*.
- **Video originals** — the `=dv` download is a high-quality re-encode, not always the raw original file. For guaranteed originals, use Google Takeout manually.
- **Verification is not a server-side hash** — Google's web API never returns a hash of the stored file, so a download is checked against the size Google reports, the HTTP `Content-Length`, the file signature, and (optionally) a second download. If you need to be certain before deleting, enable the SHA-256 double check.
- **Deletion can be refused by Google** — trash calls use the same cookie session. When Google silently rejects a write, the item is confirmed absent from the trash, reported as failed, and after three failures in a row deletion stops for the rest of the run (downloads continue).

---

## Dependencies

| Package | Purpose |
|---|---|
| `playwright` | Browser automation for login |
| `playwright-stealth` | Reduces bot-detection signals |
| `gpwc` (from GitHub) | Reverse-engineered Google Photos batchexecute API client |
| `requests` | HTTP downloads |
| `lxml` | HTML parsing (used by gpwc) |

---

## Privacy & security

- No data is sent anywhere except to Google's own servers.
- Credentials are stored locally in `~/.gphotohandler/` (cookies.txt + Chromium profile).
- The app has no network functionality beyond what is needed to talk to Google Photos.

---

## License

MIT
