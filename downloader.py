"""Download logic: stream files from the Google Photos CDN, verify them, and
optionally move the *verified* originals to the Google Photos trash.

Each photo is fetched at base_url + "=d" (original full-res).
Each video is fetched at base_url + "=dv" (high-quality transcode).

Deduplication strategy
----------------------
* Files are saved into date subfolders: dest_dir/YYYY/YYYY-MM/filename
* A manifest file (dest_dir/.gphoto_manifest.json) maps media_key →
  {"path", "size", "sha256", "verified", "deleted"}.  Skipping is based on
  media_key, NOT filename, so two different photos that happen to share a
  filename are never conflated.
* On a filename collision within the same date folder (different media_key but
  identical name), a short media_key suffix is appended before the extension:
  IMG_0001_a3f2c1b0.jpg
* Files that exist on disk without a manifest entry (manifest lost, library
  copied by hand) are adopted when their size matches the size Google reports
  for that item.

Verification (why we cannot simply compare hashes with Google)
--------------------------------------------------------------
The Google Photos web API never returns a hash of the stored file, so there is
nothing on the server side to compare a local SHA-256 against. What we can do:

1. compare the local size with the original size Google reports
   (GetBatchMediaInfo → size) — our strongest reference;
2. compare with the HTTP Content-Length of the download stream;
3. check the file's magic bytes/signature (catches truncated or HTML error
   bodies saved as .jpg);
4. optionally re-download the item and compare SHA-256 of both copies
   ("double check", 2× traffic) — the only true hash-vs-server check available.

Every file also gets a SHA-256 recorded in the manifest, which later runs use
to detect local corruption before anything is deleted on the server.
"""

from __future__ import annotations

import hashlib
import json
import queue
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Callable

import requests

import client as gphotos_api
from client import MediaItem

_CHUNK_SIZE = 256 * 1024  # 256 KB read chunks
_TIMEOUT = 60             # seconds per request
_MANIFEST_NAME = ".gphoto_manifest.json"
_TRASH_LOG_NAME = ".gphoto_trash_log.txt"
_STATE_NAME = ".gphoto_resume.json"
_ACCOUNT_NAME = ".gphoto_account.json"

_STATE_SAVE_EVERY = 25      # items between resume-state writes
_STATE_SAVE_SECONDS = 30.0  # or this many seconds, whichever comes first

_TRASH_BATCH = 50                    # dedup_keys per MoveToTrash call
_MAX_CONSECUTIVE_TRASH_FAILURES = 3  # then stop deleting, keep downloading

_IDLE_NOTE_AFTER = 15     # seconds of silence before the UI gets a heartbeat
_IDLE_TIMEOUT = 600       # seconds without any new item -> abort the job

# A connection that stays alive but sends a trickle never trips the read
# timeout, so throughput is checked explicitly.
_MIN_SPEED_BYTES = 20 * 1024       # below ~20 KB/s ...
_MIN_SPEED_WINDOW = 60.0           # ... sustained for this long => abort
_MAX_TRANSFER_SECONDS = 3600.0     # hard cap per file / per comparison

_SPACE_HEADROOM = 100 * 1024 * 1024       # keep this much free on top of a file
_MIN_FREE_BYTES = 200 * 1024 * 1024       # below this we stop the run
_LOW_SPACE_WARN = 2 * 1024 * 1024 * 1024  # below this we warn once

_THROTTLE_STRIKES = 3     # 403/429 answers before slowing down
_THROTTLE_PAUSE = 30.0    # seconds to wait when Google pushes back

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class DownloadTooSlow(RuntimeError):
    """The transfer stalled or trickled below the accepted speed."""


_RENAME_ATTEMPTS = 12
_RENAME_BASE_DELAY = 0.25  # seconds, growing linearly -> ~10 s in total


def _replace_with_retry(
    src: Path,
    dst: Path,
    attempts: int = _RENAME_ATTEMPTS,
    base_delay: float = _RENAME_BASE_DELAY,
) -> None:
    """Rename src over dst, waiting out a temporary lock.

    On Windows a rename fails with WinError 32/5 whenever *anything* holds the
    source or the target open — the search indexer, a thumbnail generator, an
    antivirus, or this very process reading the file to hash it. Those handles
    are short lived, so waiting and retrying is the correct behaviour; giving up
    immediately turns a transient touch into a failed download.
    """
    last_error: OSError | None = None
    for attempt in range(attempts):
        try:
            src.replace(dst)
            return
        except OSError as exc:
            last_error = exc
            if attempt == attempts - 1:
                break
            time.sleep(base_delay * (attempt + 1))
    assert last_error is not None
    raise OSError(
        f"{last_error} (rename retried {attempts} times; the file stays locked "
        f"by another process)"
    ) from last_error


# ── Manifest helpers ──────────────────────────────────────────────────────────

def _load_manifest(dest_dir: Path) -> dict[str, dict]:
    """Load {media_key: entry} from dest_dir.

    Entries written by older versions are plain relative-path strings; they are
    upgraded in memory to the dict form.
    """
    path = dest_dir / _MANIFEST_NAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}

    manifest: dict[str, dict] = {}
    for key, value in raw.items():
        if isinstance(value, str):
            manifest[key] = {"path": value}
        elif isinstance(value, dict) and value.get("path"):
            manifest[key] = dict(value)
    return manifest


def _save_manifest(dest_dir: Path, manifest: dict[str, dict]) -> None:
    path = dest_dir / _MANIFEST_NAME
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        _replace_with_retry(tmp, path)
    except OSError:
        pass


def _append_trash_log(dest_dir: Path, lines: list[str]) -> None:
    if not lines:
        return
    try:
        with (dest_dir / _TRASH_LOG_NAME).open("a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
    except OSError:
        pass


def read_resume_state(dest_dir: Path) -> dict | None:
    """Return the saved progress of an interrupted run, if any."""
    path = dest_dir / _STATE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("frontier_ts"):
        return None
    return data


def clear_resume_state(dest_dir: Path) -> None:
    (dest_dir / _STATE_NAME).unlink(missing_ok=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _RateMeter:
    """Items per second over a sliding window (so a slow phase is not hidden)."""

    def __init__(self, window: float = 120.0) -> None:
        self.window = window
        self.samples: list[tuple[float, int]] = []

    def update(self, processed: int, now: float) -> float:
        self.samples.append((now, processed))
        cutoff = now - self.window
        while len(self.samples) > 2 and self.samples[0][0] < cutoff:
            self.samples.pop(0)
        if len(self.samples) < 2:
            return 0.0
        (t0, p0), (t1, p1) = self.samples[0], self.samples[-1]
        elapsed = t1 - t0
        return (p1 - p0) / elapsed if elapsed > 0 else 0.0


# ── Path helpers ──────────────────────────────────────────────────────────────

def _date_subdir(dest_dir: Path, ts: int) -> Path:
    """Return dest_dir/YYYY/YYYY-MM/ for the given epoch-seconds timestamp."""
    if ts:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return dest_dir / f"{dt.year:04d}" / f"{dt.year:04d}-{dt.month:02d}"
    return dest_dir / "unknown-date"


def _unique_path(folder: Path, filename: str, media_key: str) -> Path:
    """Return a path that does not collide with existing files."""
    candidate = folder / filename
    if not candidate.exists():
        return candidate
    # Collision: insert short media_key before extension
    stem = Path(filename).stem
    ext = Path(filename).suffix
    return folder / f"{stem}_{media_key[:8]}{ext}"


def _adopt_existing(dest_dir: Path, item: MediaItem) -> Path | None:
    """Recognise a file that is already on disk without a manifest entry.

    Only trusted when the size matches the size Google reports for this item —
    a filename match alone would be unsafe (two photos can share a name) and
    could later authorize deleting the wrong photo on the server.
    """
    if not item.size:
        return None
    folder = _date_subdir(dest_dir, item.creation_timestamp)
    stem = Path(item.filename).stem
    ext = Path(item.filename).suffix
    candidates = [
        folder / item.filename,
        folder / f"{stem}_{item.media_key[:8]}{ext}",
    ]
    for candidate in candidates:
        try:
            if (
                candidate.is_file()
                and candidate.stat().st_size == item.size
                and not rendition_mismatch(candidate)
            ):
                return candidate
        except OSError:
            continue
    return None


# ── Hashing and verification ──────────────────────────────────────────────────

# Container detection by content, not by extension: Google happily serves a
# JPEG rendition under a .HEIC name (that is what "=d" does for HEIC originals),
# so the extension alone proves nothing.
_CONTAINERS_BY_EXT: dict[str, set[str]] = {
    ".jpg": {"jpeg"},
    ".jpeg": {"jpeg"},
    ".png": {"png"},
    ".gif": {"gif"},
    ".webp": {"webp"},
    ".bmp": {"bmp"},
    ".tif": {"tiff"},
    ".tiff": {"tiff"},
    ".heic": {"isobmff"},
    ".heif": {"isobmff"},
    ".avif": {"isobmff"},
    ".mp4": {"isobmff"},
    ".mov": {"isobmff"},
    ".m4v": {"isobmff"},
    ".3gp": {"isobmff"},
    ".mkv": {"matroska"},
    ".webm": {"matroska"},
    ".avi": {"avi"},
}


def _detect_container(path: Path) -> str | None:
    """Return the container actually stored in the file, or None if unknown."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if len(head) < 12:
        return None
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    # ISO base media: HEIC/HEIF/AVIF images and mp4/mov videos — "ftyp" at 4.
    if head[4:8] == b"ftyp":
        return "isobmff"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:2] == b"BM":
        return "bmp"
    return None


def rendition_mismatch(path: Path) -> bool:
    """True when the file holds a different container than its name promises."""
    expected = _CONTAINERS_BY_EXT.get(path.suffix.lower())
    if not expected:
        return False
    container = _detect_container(path)
    return container is not None and container not in expected


def _sha256_of(path: Path) -> tuple[str, int]:
    """Return (hex sha256, size in bytes) of a file."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), total


@dataclass
class Verification:
    ok: bool
    level: str = ""      # "size" | "content-length" | "hash" | ""
    reason: str = ""
    sha256: str = ""
    size: int = 0
    # True when Google's reported size disagrees with the file we have. Not
    # fatal by itself: it means the reported number describes another rendition,
    # so the hash comparison has to decide.
    size_mismatch: bool = False
    # True when the file holds a different container than its extension (for
    # example JPEG bytes in a .HEIC file). Such a copy is a rendition, not the
    # original, so it must never authorise a deletion.
    rendition_mismatch: bool = False


def _close_quietly(resp: requests.Response) -> None:
    """Close a response without letting a half-read body raise on close."""
    try:
        resp.close()
    except Exception:  # noqa: BLE001 — closing must never mask the real error
        pass


def _consume_stream(resp: requests.Response, sink, what: str) -> int:
    """Feed response chunks to `sink`, aborting a transfer that trickles.

    `iter_content()` is not usable for this: a blocking read returns only when
    the whole chunk (256 KB) has arrived, so a connection delivering 1 KB/s
    looks like one long healthy read and no speed can be measured. urllib3's
    `read1()` returns as soon as any bytes are available, which makes per-chunk
    speed checking honest. A completely silent connection is still caught by the
    60 s read timeout.
    """
    raw = getattr(resp, "raw", None)
    read1 = getattr(raw, "read1", None)
    started = time.monotonic()
    total = 0

    while True:
        chunk = read1(_CHUNK_SIZE) if read1 is not None else raw.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        sink(chunk)

        elapsed = time.monotonic() - started
        if elapsed > _MAX_TRANSFER_SECONDS:
            raise DownloadTooSlow(_too_slow_text(what, total, started))
        if elapsed > _MIN_SPEED_WINDOW and total / elapsed < _MIN_SPEED_BYTES:
            raise DownloadTooSlow(_too_slow_text(what, total, started))

    return total


def _too_slow_text(what: str, total: int, started: float) -> str:
    elapsed = max(0.001, time.monotonic() - started)
    return (
        f"{what} too slow: {total / 1024 / elapsed:.1f} KB/s over {elapsed:.0f} s "
        f"({total} bytes received)"
    )


def _stream_sha256(session: requests.Session, url: str) -> tuple[str, int]:
    """Download `url` through SHA-256 without touching the disk."""
    resp = session.get(url, stream=True, timeout=_TIMEOUT)
    try:
        resp.raise_for_status()
        digest = hashlib.sha256()
        total = _consume_stream(resp, digest.update, "hash comparison")
        return digest.hexdigest(), total
    finally:
        _close_quietly(resp)


def _server_hash_matches(
    session: requests.Session, item: MediaItem, local_sha: str, local_size: int
) -> tuple[bool, str]:
    """Compare the local copy with a fresh download of the same item.

    This is the only way to compare hashes with Google: the web API exposes no
    hash of the stored file, so "Google's hash" has to be recomputed by
    fetching the bytes again.
    """
    last_error = "no download url"
    remote_sha = remote_size = None
    for url in _url_candidates(item):
        try:
            remote_sha, remote_size = _stream_sha256(session, url)
            break
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
    if remote_sha is None or remote_size is None:
        return False, f"re-download for hash comparison failed: {last_error}"
    if remote_size != local_size:
        return False, f"re-download size {remote_size} != local size {local_size}"
    if remote_sha != local_sha:
        return False, "SHA-256 differs from Google's copy"
    return True, ""


def verify_file(
    path: Path,
    item: MediaItem,
    *,
    content_length: int = 0,
    session: requests.Session | None = None,
    double_check: bool = False,
    reference_sha256: str = "",
) -> Verification:
    """Check that `path` holds an intact copy of `item`.

    Args:
        content_length: Content-Length of the stream this file came from.
        double_check: fetch the item again and compare SHA-256 (the only real
            hash comparison against Google).
        reference_sha256: hash recorded when this file was downloaded; a
            mismatch means the local file changed since then.
    """
    if not path.is_file():
        return Verification(False, "", "file not found")
    try:
        sha, size = _sha256_of(path)
    except OSError as exc:
        return Verification(False, "", f"file is unreadable: {exc}")

    if size <= 0:
        return Verification(False, "", "empty file", sha, size)

    container = _detect_container(path)
    if container is None:
        return Verification(
            False, "", f"not a recognised image or video file ({path.suffix})", sha, size
        )
    is_rendition = rendition_mismatch(path)

    if reference_sha256 and sha != reference_sha256:
        return Verification(
            False, "", "SHA-256 differs from the value recorded at download", sha, size,
            False, is_rendition,
        )

    level = ""
    size_mismatch = False
    if content_length:
        if content_length != size:
            return Verification(
                False, "", f"Content-Length {content_length} != {size} bytes", sha, size,
                False, is_rendition,
            )
        level = "content-length"

    if item.size and not item.is_video:
        if size == item.size:
            level = "size"
        else:
            # Google's number and the file on disk disagree. For re-encoded or
            # edited items the reported size can describe a different rendition
            # than the original, so this is not fatal on its own — the hash
            # comparison below decides.
            size_mismatch = True

    if double_check and session is not None:
        ok, reason = _server_hash_matches(session, item, sha, size)
        if not ok:
            return Verification(False, "", reason, sha, size, size_mismatch, is_rendition)
        level = "hash"
    elif size_mismatch:
        return Verification(
            False, "",
            f"local size {size} != Google size {item.size}; "
            f"a SHA-256 comparison with the original download is required",
            sha, size, True, is_rendition,
        )

    return Verification(True, level, "", sha, size, size_mismatch, is_rendition)


def deletion_blocker(ver: Verification, item: MediaItem) -> str:
    """Return an empty string if the verified copy may be removed from Google."""
    if not ver.ok:
        return ver.reason or "file did not pass verification"
    if not item.dedup_key:
        return "Google returned no dedup_key for this item"
    if ver.rendition_mismatch:
        return (
            "local file holds a different format than the original — "
            "it is a rendition, not the original"
        )
    if ver.level in ("size", "hash"):
        return ""
    if item.is_video and ver.level == "content-length":
        # Videos are downloaded as a Google transcode (=dv), so the original
        # bytes are never on disk; Content-Length is all we can check.
        return ""
    return (
        "no reference size from Google (API size=0) — "
        "enable the SHA-256 double check"
    )


# ── Session and streaming ─────────────────────────────────────────────────────

def _build_session(cookies_path: Path) -> requests.Session:
    """Return a requests.Session loaded with cookies from cookies.txt."""
    session = requests.Session()
    session.headers.update({"User-Agent": _USER_AGENT})
    jar = MozillaCookieJar(str(cookies_path))
    jar.load(ignore_discard=True, ignore_expires=True)
    session.cookies.update(jar)
    return session


def _stream_to_file(session: requests.Session, url: str, dest: Path) -> tuple[int, int]:
    """Stream `url` into `dest`; return (bytes written, Content-Length or 0)."""
    resp = session.get(url, stream=True, timeout=_TIMEOUT)
    try:
        resp.raise_for_status()
        try:
            content_length = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            content_length = 0
        written = 0
        with dest.open("wb") as fh:
            written = _consume_stream(resp, fh.write, "download")
        return written, content_length
    finally:
        _close_quietly(resp)


def _url_candidates(item: MediaItem) -> list[str]:
    """Download URLs, in order of preference.

    "=d-I" returns the original bytes — a HEIC original stays HEIC. Plain "=d"
    is the old behaviour and silently hands back a JPEG *rendition* for HEIC
    originals (verified against the API: 1.5 MB JPEG instead of the 1.3 MB
    HEIC), so it is only a fallback.

    Videos have no original URL on the thumbnail host — "=d" there returns a
    JPEG thumbnail of the first frame, not the video — so only "=dv" is used.
    """
    if item.is_video:
        return [item.base_url + "=dv"]
    return [item.base_url + "=d-I", item.base_url + "=d"]


def _download_to_file(
    session: requests.Session,
    item: MediaItem,
    dest: Path,
    on_throttle: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Stream the best available rendition of `item` into `dest`.

    A 403/429 on one URL is still a signal even when the next candidate works,
    so `on_throttle` is called for every throttled answer.
    """
    last_error = "no download url"
    for url in _url_candidates(item):
        try:
            return _stream_to_file(session, url, dest)
        except DownloadTooSlow:
            raise  # the connection works, it is just not moving — retrying won't help
        except Exception as exc:  # noqa: BLE001
            if _looks_throttled(exc) and on_throttle is not None:
                on_throttle()
            last_error = str(exc)
    raise RuntimeError(last_error)


def _looks_throttled(exc: BaseException) -> bool:
    """True when Google answered with a rate-limit / refusal status."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status in (403, 429, 500, 502, 503, 504):
        return True
    text = str(exc)
    return any(code in text for code in (" 403 ", " 429 ", " 503 "))


def _free_space(dest_dir: Path) -> int:
    """Free bytes on the destination volume, or -1 when it cannot be measured."""
    try:
        return shutil.disk_usage(str(dest_dir)).free
    except OSError:
        return -1


def check_destination(dest_dir: Path) -> tuple[bool, str]:
    """Make sure the destination is usable: writable and not nearly full."""
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"cannot create {dest_dir}: {exc}"
    free = _free_space(dest_dir)
    if free < 0:
        return True, "free space unknown"
    if free < _MIN_FREE_BYTES:
        return False, f"only {free / (1024 ** 3):.2f} GB free in {dest_dir}"
    return True, f"{free / (1024 ** 3):.2f} GB free in {dest_dir}"


def _remote_content_length(session: requests.Session, item: MediaItem) -> int:
    """Best-effort Content-Length for the downloadable file (0 if unknown)."""
    for url in _url_candidates(item):
        value = _content_length_for(session, url)
        if value:
            return value
    return 0


def _content_length_for(session: requests.Session, url: str) -> int:
    try:
        resp = session.head(url, timeout=_TIMEOUT, allow_redirects=True)
        if resp.status_code < 400:
            value = int(resp.headers.get("Content-Length") or 0)
            if value:
                return value
    except Exception:  # noqa: BLE001
        pass
    # Fallback for CDNs that refuse HEAD: one ranged GET, total from Content-Range.
    try:
        resp = session.get(
            url, timeout=_TIMEOUT, headers={"Range": "bytes=0-0"}, stream=True
        )
        try:
            if resp.status_code in (200, 206):
                content_range = resp.headers.get("Content-Range") or ""
                if "/" in content_range:
                    total = content_range.rsplit("/", 1)[-1].strip()
                    if total.isdigit():
                        return int(total)
                return int(resp.headers.get("Content-Length") or 0)
        finally:
            resp.close()
    except Exception:  # noqa: BLE001
        return 0
    return 0


# ── Core download ─────────────────────────────────────────────────────────────

@dataclass
class DownloadOutcome:
    rel_path: str = ""
    path: Path | None = None
    skipped: bool = False       # already on disk, nothing fetched
    adopted: bool = False       # recognised on disk without a manifest entry
    error: str = ""             # hard failure — nothing usable on disk
    throttled: bool = False     # Google answered 403/429/503 for this item
    warning: str = ""           # file saved but not verified
    repaired: bool = False      # an existing (stale/transcoded) copy was replaced
    content_length: int = 0
    ver: Verification | None = None


def _claim_path(
    candidate: Path,
    dest_dir: Path,
    media_key: str,
    path_owner: dict[str, str] | None,
) -> Path:
    """Make sure a file path belongs to exactly one media_key.

    Two different items can end up with the same file name (the same photo
    uploaded twice, or an adopted file matched twice). Downloading both into one
    path makes two workers fight over the same .part file — which is exactly how
    WinError 32/2/5 showed up in the logs — so the second item gets its own name.
    """
    if path_owner is None:
        return candidate
    stem, ext = candidate.stem, candidate.suffix
    attempt = candidate
    for _ in range(5):
        rel = attempt.relative_to(dest_dir).as_posix()
        owner = path_owner.get(rel)
        if owner in (None, media_key):
            path_owner[rel] = media_key
            return attempt
        attempt = attempt.with_name(f"{stem}_{media_key[:8]}{ext}")
        stem = attempt.stem
    return attempt


def download_item(
    session: requests.Session,
    item: MediaItem,
    dest_dir: Path,
    manifest: dict[str, dict],
    *,
    double_check: bool = False,
    on_throttle: Callable[[], None] | None = None,
    path_owner: dict[str, str] | None = None,
) -> DownloadOutcome:
    """Download and verify one media item (or reuse a verified local copy)."""
    # 1. Manifest hit — skip by media_key, but re-download a damaged file or a
    #    file whose content is not the format its own name promises (older
    #    versions saved JPEG renditions as .HEIC because "=d" transcodes).
    entry = manifest.get(item.media_key)
    target: Path | None = None
    repaired = False
    if entry:
        existing = dest_dir / str(entry.get("path") or "")
        try:
            existing_ok = existing.is_file() and existing.stat().st_size > 0
            local_size = existing.stat().st_size if existing_ok else 0
            recorded_size = int(entry.get("size") or 0)
            same_size = not recorded_size or local_size == recorded_size
            # A file downloaded by an older version came from "=d", which for a
            # JPEG is a rendition a few hundred bytes smaller than the original
            # (EXIF stripped). Google reports the original size, so a mismatch
            # means the local copy is stale and must be fetched again as "=d-I".
            # The marker stops a second re-download when the two sizes simply
            # never agree.
            stale_size = bool(
                existing_ok
                and item.size
                and not entry.get("api_size_mismatch")
                and local_size != item.size
            )
            if existing_ok and same_size and not stale_size and not rendition_mismatch(existing):
                size = existing.stat().st_size
                return DownloadOutcome(
                    rel_path=str(entry["path"]),
                    path=existing,
                    skipped=True,
                    ver=Verification(
                        True, str(entry.get("verified") or ""), "",
                        str(entry.get("sha256") or ""), size,
                    ),
                )
            if existing_ok:
                # Re-download over the same path instead of leaving a broken,
                # stale or transcoded file next to its replacement.
                target = _claim_path(existing, dest_dir, item.media_key, path_owner)
                repaired = stale_size or rendition_mismatch(existing)
        except (OSError, ValueError, TypeError):
            pass
        # Manifest entry exists but the file is missing/truncated — re-download.

    # 2. No manifest entry: adopt a file that is already on disk.
    adopted = _adopt_existing(dest_dir, item)
    if adopted is not None:
        rel_path = adopted.relative_to(dest_dir).as_posix()
        size = adopted.stat().st_size
        # Nothing was downloaded from Google for this file, so it is recorded
        # WITHOUT a reference hash: before it may authorise a deletion, the
        # delete path has to re-download the item and compare SHA-256.
        manifest[item.media_key] = {
            "path": rel_path,
            "size": size,
            "sha256": "",
            "verified": "",
            "deleted": False,
            "adopted": True,
        }
        container = _detect_container(adopted)
        warning = "" if container else f"not a recognised image or video ({adopted.suffix})"
        return DownloadOutcome(rel_path=rel_path, path=adopted, skipped=True,
                               adopted=True, warning=warning,
                               ver=Verification(True, "", "", "", size))

    # 3. Real download, to a temporary file so a crash never leaves a
    #    half-written file that looks complete.
    if target is None:
        folder = _date_subdir(dest_dir, item.creation_timestamp)
        folder.mkdir(parents=True, exist_ok=True)
        target = _unique_path(folder, item.filename, item.media_key)
    target = _claim_path(target, dest_dir, item.media_key, path_owner)
    dest_path = target
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    rel_path = dest_path.relative_to(dest_dir).as_posix()
    part = dest_path.with_name(dest_path.name + ".part")

    try:
        written, content_length = _download_to_file(
            session, item, part, on_throttle=on_throttle
        )
    except Exception as exc:  # noqa: BLE001
        part.unlink(missing_ok=True)
        return DownloadOutcome(rel_path=item.filename, error=str(exc),
                               throttled=_looks_throttled(exc))

    if written <= 0:
        part.unlink(missing_ok=True)
        return DownloadOutcome(rel_path=item.filename, error="server returned 0 bytes")

    _replace_with_retry(part, dest_path)

    ver = verify_file(
        dest_path,
        item,
        content_length=content_length,
        session=session,
        double_check=double_check,
    )
    new_entry = {
        "path": rel_path,
        "size": ver.size,
        "sha256": ver.sha256,
        "verified": ver.level,
        "deleted": False,
    }
    if item.size and not item.is_video and ver.size != item.size:
        # Google's reported size and the file it serves disagree for this item;
        # remember it so the next run does not download it again for nothing.
        new_entry["api_size_mismatch"] = True
    manifest[item.media_key] = new_entry
    return DownloadOutcome(
        rel_path=rel_path,
        path=dest_path,
        warning="" if ver.ok else ver.reason,
        repaired=repaired,
        content_length=content_length,
        ver=ver,
    )


# ── Whole-job pipeline ────────────────────────────────────────────────────────

def run_download_job(
    cookies_path: Path,
    items,  # Iterable[MediaItem]
    dest_dir: Path,
    progress_queue: queue.Queue,
    cancel_event: threading.Event,
    on_enumerate_progress: Callable[[int], None] | None = None,
    delete_after: bool = False,
    delete_videos: bool = False,
    double_check: bool = False,
    state_meta: dict | None = None,
    workers: int = 1,
    account_index: int = 0,
    account_email: str = "",
) -> None:
    """Execute a download job with concurrent enumeration and downloading.

    A producer thread enumerates items via the API while `workers` threads
    download, verify and (optionally) delete them. Downloads are network bound,
    so a few in parallel multiply throughput; every piece of job state
    (counters, the trash buffer, the resume bookmark) is guarded by a lock.

    Progress queue message shapes:
      {"phase": "dl",    "done": int, "enumerated": int,
       "current": str, "status": str, "skipped": int, "errors": int,
       "trashed": int, "delete_skipped": int}
      {"phase": "trash", "trashed": int, "failed": int, "reason": str}
      {"phase": "done",  "cancelled": bool, "done": int, "skipped": int,
       "errors": int, "trashed": int, "trash_errors": int,
       "delete_skipped": int, "fatal_error": str|None}
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(dest_dir)
    workers = max(1, min(int(workers or 1), 8))

    # Which Google account last worked in this folder. Switching accounts in the
    # same folder is fine: the manifest is keyed by media_key, so entries from
    # both accounts live side by side and existing files are adopted by size.
    previous_account = ""
    try:
        marker = json.loads((dest_dir / _ACCOUNT_NAME).read_text(encoding="utf-8"))
        previous_account = str(marker.get("email") or "")
    except (OSError, json.JSONDecodeError):
        previous_account = ""

    counts = {
        "done": 0, "skipped": 0, "errors": 0, "trashed": 0,
        "trash_errors": 0, "delete_skipped": 0, "compared": 0, "throttled": 0,
    }
    processed_keys: set[str] = set()   # guards against a duplicated listing
    counters_lock = threading.Lock()
    manifest_lock = threading.Lock()      # serialises manifest snapshots
    trash_lock = threading.RLock()        # one trash conversation at a time
    meter_lock = threading.Lock()
    state_lock = threading.Lock()         # resume bookmark

    def bump(key: str, n: int = 1) -> None:
        with counters_lock:
            counts[key] += n

    def snap() -> dict:
        with counters_lock:
            return dict(counts)

    def _emit(status: str, current: str = "") -> None:
        s = snap()
        progress_queue.put({
            "phase": "dl",
            "done": s["done"],
            "enumerated": enumerated_count[0],
            "current": current,
            "status": status,
            "skipped": s["skipped"],
            "errors": s["errors"],
            "trashed": s["trashed"],
            "delete_skipped": s["delete_skipped"],
            "compared": s["compared"],
            "throttled": s["throttled"],
            **_progress_fields(),
        })

    def _save_manifest_now() -> None:
        with manifest_lock:
            _save_manifest(dest_dir, dict(manifest))

    low_space_flagged = [False]

    def _space_warn_once() -> bool:
        with counters_lock:
            if low_space_flagged[0]:
                return False
            low_space_flagged[0] = True
            return True

    meter = _RateMeter()

    def _progress_fields() -> dict:
        """Throughput and ETA for the progress line (cheap, no I/O)."""
        s = snap()
        processed = s["done"] + s["skipped"] + s["errors"]
        with meter_lock:
            rate = meter.update(processed, time.monotonic())
        total = enumerated_count[0]
        eta = (total - processed) / rate if rate > 0 and total > processed else None
        return {"processed": processed, "rate": rate, "eta": eta}

    # Resume bookkeeping: remember how far back the processed items reach, so a
    # restarted run can list the library from that date instead of the top.
    frontier_ts: int | None = None
    state_path = dest_dir / _STATE_NAME
    state_items_since_save = 0
    state_saved_at = time.monotonic()

    def _save_state(force: bool = False) -> None:
        nonlocal state_items_since_save, state_saved_at
        if state_meta is None or frontier_ts is None:
            return
        now = time.monotonic()
        if not force:
            if state_items_since_save < _STATE_SAVE_EVERY and now - state_saved_at < _STATE_SAVE_SECONDS:
                return
        s = snap()
        try:
            payload = {
                "frontier_ts": int(frontier_ts),
                "processed": s["done"] + s["skipped"] + s["errors"],
                "updated_at": _now_iso(),
                "meta": state_meta,
            }
            tmp = state_path.with_name(state_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            _replace_with_retry(tmp, state_path)
            state_items_since_save = 0
            state_saved_at = now
        except OSError:
            pass

    def _note_item(item: MediaItem) -> None:
        """Track the oldest processed date and persist progress now and then."""
        nonlocal frontier_ts, state_items_since_save
        with state_lock:
            ts = int(item.creation_timestamp or 0)
            if ts:
                frontier_ts = ts if frontier_ts is None else min(frontier_ts, ts)
            state_items_since_save += 1
            _save_state()
    # Mutable so the producer thread can update it and the workers can read it.
    enumerated_count: list[int] = [0]
    producer_error: list[str] = []
    fatal_errors: list[str] = []
    stop_event = threading.Event()

    # Which media_key owns which file path. Two items sharing one path used to
    # make two workers write the same .part and then fight over the rename
    # (WinError 32/2/5 in the logs), so the manifest is pre-flighted.
    path_owner: dict[str, str] = {}
    shared_paths = 0
    for key, entry in manifest.items():
        recorded = entry.get("path") if isinstance(entry, dict) else None
        if not recorded:
            continue
        owner = path_owner.get(recorded)
        if owner is None:
            path_owner[recorded] = key
        elif owner != key:
            shared_paths += 1
    if shared_paths:
        _emit(
            f"{shared_paths} manifest entries share a file path with another item — "
            f"they will be saved under separate names"
        )

    if manifest:
        deleted_count = sum(1 for entry in manifest.values() if entry.get("deleted"))
        _emit(
            f"Manifest in this folder: {len(manifest)} entries, "
            f"{deleted_count} already deleted on Google — it will be extended, not replaced"
        )
    if previous_account and account_email and previous_account.lower() != account_email.lower():
        _emit(
            f"This folder was last used by {previous_account}; switching to {account_email}. "
            f"Existing files are adopted and new items are added to the same manifest"
        )
    if account_email:
        try:
            (dest_dir / _ACCOUNT_NAME).write_text(
                json.dumps({"email": account_email, "index": account_index}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    # Adaptive concurrency: Google answers 403/429 when it has had enough, and
    # the right reaction is to back off, not to hammer harder.
    parallel_limit = [workers]
    throttle_lock = threading.Lock()
    throttle_strikes = [0]
    pause_until = [0.0]

    def _wait_out_pause() -> None:
        while True:
            remaining = pause_until[0] - time.monotonic()
            if remaining <= 0 or cancel_event.is_set() or stop_event.is_set():
                return
            time.sleep(min(1.0, remaining))

    def _note_throttled() -> None:
        with throttle_lock:
            bump("throttled")
            strikes = throttle_strikes[0] = throttle_strikes[0] + 1
            if strikes % _THROTTLE_STRIKES == 0:
                pause_until[0] = time.monotonic() + _THROTTLE_PAUSE
                if parallel_limit[0] > 1:
                    parallel_limit[0] = max(1, parallel_limit[0] // 2)
                _emit(
                    f"Google is throttling — pausing {_THROTTLE_PAUSE:g} s and "
                    f"reducing parallel downloads to {parallel_limit[0]}"
                )

    # Deletion state (only used when delete_after is on).
    trash_client = None
    trash_buffer: list[MediaItem] = []
    trash_known: set[str] = set()   # media keys confirmed to be in the trash
    consecutive_trash_failures = 0
    deletion_disabled = ""

    def _flush_trash_locked() -> None:
        nonlocal trash_client, consecutive_trash_failures, deletion_disabled

        if not trash_buffer or deletion_disabled:
            return
        batch = list(trash_buffer)
        trash_buffer.clear()

        if trash_client is None:
            try:
                trash_client = gphotos_api.make_api_client(cookies_path, account_index)
            except Exception as exc:  # noqa: BLE001
                deletion_disabled = f"API client for deletion unavailable: {exc}"
                bump("trash_errors", len(batch))
                progress_queue.put({
                    "phase": "trash", "trashed": 0, "failed": len(batch),
                    "reason": deletion_disabled,
                })
                return

        keys = [it.dedup_key for it in batch if it.dedup_key]
        ok, detail = gphotos_api.move_to_trash(trash_client, keys)
        confirmed: dict[str, bool] = {}
        if ok:
            # The trash listing is the proof, not GetItemInfo: on this account
            # ItemInfo comes back without trash_timestamp, which made every
            # successful deletion look like a failure.
            pending = [it.media_key for it in batch if it.media_key not in trash_known]
            if pending:
                try:
                    trash_known.update(
                        gphotos_api.trash_contains(trash_client, pending)
                    )
                except Exception:  # noqa: BLE001
                    pass
            confirmed = {it.media_key: it.media_key in trash_known for it in batch}

        moved = failed = 0
        log_lines: list[str] = []
        for it in batch:
            if confirmed.get(it.media_key):
                entry = dict(manifest.get(it.media_key) or {})
                entry["deleted"] = True
                entry["deleted_at"] = _now_iso()
                entry.setdefault("path", it.filename)
                manifest[it.media_key] = entry
                moved += 1
                log_lines.append(
                    f"{_now_iso()}\t{it.media_key}\t{entry.get('path', '')}\t"
                    f"{entry.get('verified', '')}"
                )
            else:
                failed += 1

        _append_trash_log(dest_dir, log_lines)
        bump("trashed", moved)
        bump("trash_errors", failed)

        if failed and not moved:
            consecutive_trash_failures += 1
            if consecutive_trash_failures >= _MAX_CONSECUTIVE_TRASH_FAILURES:
                deletion_disabled = (
                    f"deletion stopped after {consecutive_trash_failures} failed "
                    f"attempts in a row ({detail or 'items did not reach the trash'})"
                )
        else:
            consecutive_trash_failures = 0

        progress_queue.put({
            "phase": "trash",
            "trashed": moved,
            "failed": failed,
            "reason": deletion_disabled or detail,
        })

    def _flush_trash() -> None:
        with trash_lock:
            _flush_trash_locked()

    def _maybe_delete(item: MediaItem, outcome: DownloadOutcome, session: requests.Session) -> None:
        if not delete_after or deletion_disabled:
            return
        if not outcome.rel_path or outcome.path is None or outcome.error:
            return
        entry = manifest.get(item.media_key) or {}
        if entry.get("deleted"):
            return
        if item.is_video and not delete_videos:
            return

        # Re-verify right now: the copy must be intact *at the moment* we are
        # about to remove the only remaining original from the server.
        #
        # A hash recorded at download time is a trusted reference. Files that
        # were already on disk (downloaded by an older version, adopted from
        # disk) have no such hash, so comparing hashes with Google means
        # fetching the item once more — mandatory for them, independent of the
        # "double check" checkbox.
        reference_sha = str(entry.get("sha256") or "")
        compare_with_google = double_check or not reference_sha

        content_length = outcome.content_length
        if not content_length and (item.is_video or not item.size):
            content_length = _remote_content_length(session, item)

        def _run_verify(compare: bool) -> Verification:
            if compare:
                bump("compared")
                _emit(f"Comparing SHA-256 with Google: {outcome.rel_path}", outcome.rel_path)
            return verify_file(
                outcome.path,
                item,
                content_length=content_length,
                session=session,
                double_check=compare,
                reference_sha256=reference_sha,
            )

        ver = _run_verify(compare_with_google)
        if ver.size_mismatch and not ver.ok and not compare_with_google:
            # Google's reported size does not describe the file that =d serves
            # (re-encoded or edited item). Spend one download to compare hashes
            # instead of giving up: equal bytes still prove the local copy is
            # exactly what Google stores.
            compare_with_google = True
            ver = _run_verify(True)

        blocker = deletion_blocker(ver, item)
        if blocker:
            bump("delete_skipped")
            _emit(f"Kept on Google — {outcome.rel_path}: {blocker}", outcome.rel_path)
            return

        entry = dict(entry)
        entry.update({
            "path": outcome.rel_path,
            "size": ver.size,
            "sha256": ver.sha256,
            "verified": ver.level or entry.get("verified") or "",
            "deleted": False,
        })
        manifest[item.media_key] = entry
        with trash_lock:
            trash_buffer.append(item)
            if len(trash_buffer) >= _TRASH_BATCH:
                _flush_trash_locked()

    _SENTINEL = object()
    item_queue: queue.Queue = queue.Queue()  # unbounded — MediaItem objects are tiny

    def _producer() -> None:
        try:
            for item in items:
                if cancel_event.is_set() or stop_event.is_set():
                    break
                item_queue.put(item)
                enumerated_count[0] += 1
        except Exception as exc:  # noqa: BLE001
            producer_error.append(str(exc))
            # Surface the error immediately — don't wait for downloads to drain.
            progress_queue.put({
                "phase": "enum_error",
                "error": str(exc),
                "enumerated": enumerated_count[0],
            })
        else:
            # Enumeration finished cleanly — tell the UI now.
            progress_queue.put({
                "phase": "enum_done",
                "enumerated": enumerated_count[0],
            })
        finally:
            # One sentinel per worker, so every one of them can stop.
            for _ in range(workers):
                item_queue.put(_SENTINEL)

    producer_thread = threading.Thread(target=_producer, name="enumerator", daemon=True)
    producer_thread.start()

    def _stop_with(reason: str) -> None:
        if not fatal_errors:
            fatal_errors.append(reason)
        stop_event.set()

    def _worker(index: int) -> None:
        """Pull items, download/verify them and keep the job state in sync."""
        session = _build_session(cookies_path)
        last_event = time.monotonic()
        last_idle_note = 0
        try:
            while True:
                if cancel_event.is_set() or stop_event.is_set():
                    break
                if index >= parallel_limit[0]:
                    # Concurrency was lowered after Google pushed back.
                    break
                try:
                    item = item_queue.get(timeout=0.5)
                except queue.Empty:
                    if not producer_thread.is_alive() and item_queue.empty():
                        # The producer is gone and nothing is left to pick up.
                        break
                    idle = time.monotonic() - last_event
                    if idle > _IDLE_TIMEOUT:
                        _stop_with(
                            f"enumeration stopped responding for {int(idle)} s — "
                            f"job aborted, {snap()['done']} file(s) downloaded"
                        )
                        break
                    if index == 0 and idle > _IDLE_NOTE_AFTER and int(idle) // _IDLE_NOTE_AFTER != last_idle_note:
                        last_idle_note = int(idle) // _IDLE_NOTE_AFTER
                        _emit(f"Waiting for the library listing… ({int(idle)} s without new items)")
                    continue
                if item is _SENTINEL:
                    break
                last_event = time.monotonic()

                # The library listing occasionally hands out the same item
                # twice. Two workers on one media_key would write the same
                # .part file and then fight over the rename.
                with counters_lock:
                    duplicated = item.media_key in processed_keys
                    processed_keys.add(item.media_key)
                if duplicated:
                    _emit(f"Skipped (duplicate listing): {item.filename}", item.filename)
                    continue

                # Space is checked before every file: a full disk halfway
                # through a backup produces truncated files that look like
                # network errors.
                free = _free_space(dest_dir)
                if free >= 0:
                    if free < _MIN_FREE_BYTES:
                        _stop_with(
                            f"not enough free space in {dest_dir}: "
                            f"{free / (1024 ** 3):.2f} GB left, stopped before writing"
                        )
                        break
                    if item.size and free < item.size + _SPACE_HEADROOM:
                        _stop_with(
                            f"not enough free space for {item.filename}: needs "
                            f"{item.size / (1024 ** 2):.0f} MB plus headroom, "
                            f"{free / (1024 ** 3):.2f} GB left"
                        )
                        break
                    if free < _LOW_SPACE_WARN and _space_warn_once():
                        _emit(f"Low disk space: {free / (1024 ** 3):.2f} GB left in {dest_dir}")

                _wait_out_pause()
                outcome = download_item(
                    session, item, dest_dir, manifest, double_check=double_check,
                    on_throttle=_note_throttled, path_owner=path_owner,
                )

                if outcome.error:
                    bump("errors")
                    status = f"ERROR — {outcome.rel_path}: {outcome.error}"
                elif outcome.warning:
                    bump("done")
                    verb = "Adopted from disk" if outcome.adopted else "Downloaded"
                    status = f"{verb}, NOT verified: {outcome.rel_path} — {outcome.warning}"
                    _save_manifest_now()
                elif outcome.skipped:
                    bump("skipped")
                    label = "already on disk" if not outcome.adopted else "adopted from disk"
                    status = f"Skipped ({label}): {outcome.rel_path}"
                elif outcome.repaired:
                    bump("done")
                    status = f"Repaired (fetched the original): {outcome.rel_path}"
                    _save_manifest_now()
                else:
                    bump("done")
                    status = f"Downloaded: {outcome.rel_path}"
                    _save_manifest_now()

                _maybe_delete(item, outcome, session)
                _note_item(item)
                _emit(status, outcome.rel_path)
        except Exception as exc:  # noqa: BLE001
            _stop_with(f"worker {index + 1} failed: {exc}")

    worker_threads = [
        threading.Thread(target=_worker, args=(i,), name=f"worker-{i + 1}", daemon=True)
        for i in range(workers)
    ]
    for thread in worker_threads:
        thread.start()
    for thread in worker_threads:
        thread.join()

    try:
        producer_thread.join(timeout=5)

        if producer_error and not fatal_errors:
            fatal_errors.append(f"Enumeration error: {producer_error[0]}")

        # Pending deletions are only flushed on a clean finish: if the user
        # cancelled, leave the remaining originals untouched on the server.
        if delete_after and not cancel_event.is_set():
            _flush_trash()

        if state_meta is not None:
            if cancel_event.is_set() or fatal_errors:
                _save_state(force=True)  # interrupted — keep the bookmark
            else:
                clear_resume_state(dest_dir)  # finished — nothing left to resume
    except Exception as exc:  # noqa: BLE001 — a cleanup error must not hang the UI
        if not fatal_errors:
            fatal_errors.append(f"cleanup failed: {exc}")

    _save_manifest_now()
    final = snap()
    progress_queue.put({
        "phase": "done",
        "cancelled": cancel_event.is_set(),
        "done": final["done"],
        "skipped": final["skipped"],
        "errors": final["errors"],
        "trashed": final["trashed"],
        "trash_errors": final["trash_errors"],
        "delete_skipped": final["delete_skipped"],
        "compared": final["compared"],
        "throttled": final["throttled"],
        "deletion_disabled": deletion_disabled,
        "fatal_error": fatal_errors[0] if fatal_errors else None,
    })
