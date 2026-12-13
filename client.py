"""Google Photos library/album enumeration via the gpwc batchexecute client.

LibraryItem and AlbumItem from gpwc do not include filenames or original file
sizes, so we batch-fetch them via GetBatchMediaInfo before yielding each
MediaItem.

This module also exposes the two write-side helpers used by the "delete after
verified download" path: move_to_trash() and media_in_trash().
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

# ── Helpers ──────────────────────────────────────────────────────────────────

# Timestamps from the Google Photos batchexecute API are in milliseconds.
# _to_seconds() converts them to epoch seconds for use with datetime / filters.
_MS_THRESHOLD = 1_000_000_000_000  # anything > 10^12 is almost certainly ms

def _to_seconds(ts: int | None) -> int:
    if not ts:
        return 0
    return ts // 1000 if ts > _MS_THRESHOLD else ts


# ── Data types ────────────────────────────────────────────────────────────────

@dataclass
class MediaItem:
    media_key: str
    filename: str
    base_url: str           # lh3.googleusercontent.com/… — append =d or =dv
    creation_timestamp: int  # Unix epoch seconds
    is_video: bool
    # Needed to delete the item later; empty if the API did not provide it.
    dedup_key: str = ""
    # Original size in bytes as reported by GetBatchMediaInfo (0 = unknown).
    # This is our only trustworthy reference for verifying a download, because
    # the web API never exposes a hash of the stored file.
    size: int = 0
    # True when the stored copy is the untouched original (not re-encoded by
    # Google to "Storage saver" quality).
    is_original_quality: bool = False


@dataclass
class Album:
    media_key: str
    title: str
    item_count: int


# ── Internal helpers ──────────────────────────────────────────────────────────

_BATCH_SIZE = 50  # items per GetBatchMediaInfo call
_PAGE_RETRY_DELAY = 2.0  # seconds before retrying a failed page request


@dataclass
class _MediaInfo:
    filename: str
    size: int
    is_original_quality: bool


def _make_client(cookies_path: Path, account_index: int = 0):
    """Instantiate gpwc.Client; raises RuntimeError if authentication fails."""
    try:
        from gpwc import Client  # type: ignore
        return Client(str(cookies_path), log_level="ERROR", account_index=account_index)
    except Exception as exc:
        raise RuntimeError(
            f"Could not connect to Google Photos — "
            f"try re-authenticating. ({exc})"
        ) from exc


def _fetch_media_info(gpwc_client, media_keys: list[str]) -> dict[str, _MediaInfo]:
    """Return {media_key: _MediaInfo} for a list of media keys."""
    from gpwc import payloads  # type: ignore

    result: dict[str, _MediaInfo] = {}
    for i in range(0, len(media_keys), _BATCH_SIZE):
        chunk = media_keys[i : i + _BATCH_SIZE]
        resp = payloads.GetBatchMediaInfo(chunk).execute(gpwc_client)
        if resp.success and resp.data:
            for info in resp.data:
                if info.media_key:
                    result[info.media_key] = _MediaInfo(
                        filename=info.file_name or "",
                        size=info.size or 0,
                        is_original_quality=bool(info.is_original_quality),
                    )
    return result


def _fetch_filenames(gpwc_client, media_keys: list[str]) -> dict[str, str]:
    """Return {media_key: filename} for a list of media keys."""
    return {
        key: info.filename
        for key, info in _fetch_media_info(gpwc_client, media_keys).items()
        if info.filename
    }


def _fallback_filename(media_key: str, is_video: bool) -> str:
    ext = ".mp4" if is_video else ".jpg"
    return f"{media_key}{ext}"


_INVALID_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)
}


def safe_filename(name: str) -> str:
    """Turn a name from Google into something Windows will actually create.

    Google happily reports names like "18-08-12 09:54:17.png" or "????0032.jpg";
    on Windows those fail with WinError 123, which used to abort a whole worker.
    Illegal characters, control characters, trailing dots/spaces and reserved
    device names are all handled, and very long stems are shortened.
    """
    cleaned = "".join(
        "_" if (char in _INVALID_CHARS or ord(char) < 32) else char
        for char in (name or "")
    ).strip()
    if not cleaned:
        return ""

    stem, dot, extension = cleaned.rpartition(".")
    if not dot:
        stem, extension = cleaned, ""
    stem = stem.rstrip(" .") or "file"
    extension = extension.rstrip(" .")
    if stem.upper() in _RESERVED_NAMES:
        stem = f"_{stem}"
    if len(stem) > 120:
        stem = stem[:120].rstrip(" .")
    return f"{stem}.{extension}" if extension else stem


def _build_item(item, info: _MediaInfo | None, is_video: bool) -> MediaItem:
    """Build a MediaItem from a gpwc LibraryItem/AlbumItem plus its batch info."""
    media_key = item.media_key
    filename = safe_filename(info.filename if info else "")
    if not filename:
        filename = _fallback_filename(media_key, is_video)
    return MediaItem(
        media_key=media_key,
        filename=filename,
        base_url=item.thumbnail_url,
        creation_timestamp=_to_seconds(item.creation_timestamp or item.timestamp or 0),
        is_video=is_video,
        dedup_key=getattr(item, "dedup_key", None) or "",
        size=(info.size if info else 0) or 0,
        is_original_quality=bool(info.is_original_quality) if info else False,
    )


# ── Public API: read ──────────────────────────────────────────────────────────

def list_albums(
    cookies_path: Path,
    cancel_event: threading.Event | None = None,
    account_index: int = 0,
) -> list[Album]:
    """Return all albums in the user's Google Photos library."""
    from gpwc import payloads  # type: ignore

    client = _make_client(cookies_path, account_index)
    albums: list[Album] = []
    page_id = None

    while True:
        if cancel_event and cancel_event.is_set():
            break
        resp = payloads.GetAlbumsPage(page_id=page_id).execute(client)
        if not resp.success or not resp.data or not resp.data.items:
            break
        for album in resp.data.items:
            albums.append(Album(
                media_key=album.media_key,
                title=album.title or "(untitled)",
                item_count=album.item_count or 0,
            ))
        page_id = resp.data.next_page_id
        if not page_id:
            break

    return albums


def list_all_media(
    cookies_path: Path,
    start_ts: int | None = None,
    end_ts: int | None = None,
    media_type: str = "ALL",
    progress_cb: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
    resume_ts: int | None = None,
    account_index: int = 0,
) -> Iterator[MediaItem]:
    """Yield every MediaItem in the library, applying optional filters.

    Args:
        start_ts: Earliest creation timestamp to include (epoch seconds, inclusive).
        end_ts:   Latest creation timestamp to include (epoch seconds, inclusive).
        media_type: One of "ALL", "PHOTO", "VIDEO".
        progress_cb: Called with a running count of items yielded so far.
        cancel_event: Set this to abort the iteration early.
        resume_ts: Continue an interrupted run — the listing starts at this
            timestamp and walks backwards, so already-processed items are not
            listed again. The API takes milliseconds; we send seconds * 1000.
    """
    from gpwc import payloads  # type: ignore

    client = _make_client(cookies_path, account_index)
    page_id = None
    count = 0
    first_page = True
    # Google can keep handing out pages after the library is exhausted (an
    # expired page token makes it serve the same items again). Without these
    # guards the enumeration never ends: the counter climbs forever while every
    # item is skipped as a duplicate.
    seen_keys: set[str] = set()
    seen_pages: set[str] = set()

    while True:
        if cancel_event and cancel_event.is_set():
            return

        first_page_kwargs = {}
        if first_page and resume_ts:
            first_page_kwargs["timestamp"] = int(resume_ts) * 1000
        first_page = False

        try:
            resp = payloads.GetLibraryPageByTakenDate(
                page_id=page_id, **first_page_kwargs
            ).execute(client)
        except TypeError:
            # gpwc's parser chokes on a null page, and Google answers exactly
            # that when the cursor points before the oldest item (or the page
            # token is dead). Either way there is nothing more to list.
            return
        except Exception:
            if cancel_event and cancel_event.is_set():
                return
            time.sleep(_PAGE_RETRY_DELAY)
            try:
                resp = payloads.GetLibraryPageByTakenDate(
                    page_id=page_id, **first_page_kwargs
                ).execute(client)
            except TypeError:
                return
            except Exception:
                raise

        if not resp.success or not resp.data or not resp.data.items:
            return

        page_items = resp.data.items
        fresh_items = [item for item in page_items if item.media_key not in seen_keys]
        if not fresh_items:
            return  # nothing new on this page — we are done
        seen_keys.update(item.media_key for item in page_items)

        media_keys = [item.media_key for item in fresh_items]
        try:
            infos = _fetch_media_info(client, media_keys)
        except Exception:  # noqa: BLE001 — fall back to media_key names
            infos = {}

        for item in fresh_items:
            if cancel_event and cancel_event.is_set():
                return

            ts = _to_seconds(item.creation_timestamp or item.timestamp or 0)
            if start_ts is not None and ts < start_ts:
                continue
            if end_ts is not None and ts > end_ts:
                continue

            is_video = item.video_duration is not None
            if media_type == "PHOTO" and is_video:
                continue
            if media_type == "VIDEO" and not is_video:
                continue

            yield _build_item(item, infos.get(item.media_key), is_video)
            count += 1
            if progress_cb:
                progress_cb(count)

        page_id = resp.data.next_page_id
        if not page_id or page_id in seen_pages:
            return
        seen_pages.add(page_id)


def list_album_media(
    cookies_path: Path,
    album_media_key: str,
    media_type: str = "ALL",
    progress_cb: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
    account_index: int = 0,
) -> Iterator[MediaItem]:
    """Yield every MediaItem in a specific album."""
    from gpwc import payloads  # type: ignore

    client = _make_client(cookies_path, account_index)
    page_id = None
    count = 0
    seen_keys: set[str] = set()
    seen_pages: set[str] = set()

    while True:
        if cancel_event and cancel_event.is_set():
            return

        try:
            resp = payloads.GetAlbumPage(
                media_key=album_media_key,
                page_id=page_id,
            ).execute(client)
        except TypeError:
            return  # null page from the API — nothing left in this album
        except Exception:
            if cancel_event and cancel_event.is_set():
                return
            time.sleep(_PAGE_RETRY_DELAY)
            try:
                resp = payloads.GetAlbumPage(
                    media_key=album_media_key,
                    page_id=page_id,
                ).execute(client)
            except TypeError:
                return
            except Exception:
                raise

        if not resp.success or not resp.data or not resp.data.items:
            return

        page_items = resp.data.items
        fresh_items = [item for item in page_items if item.media_key not in seen_keys]
        if not fresh_items:
            return
        seen_keys.update(item.media_key for item in page_items)

        media_keys = [item.media_key for item in fresh_items]
        try:
            infos = _fetch_media_info(client, media_keys)
        except Exception:  # noqa: BLE001 — fall back to media_key names
            infos = {}

        for item in fresh_items:
            if cancel_event and cancel_event.is_set():
                return

            is_video = item.video_duration is not None
            if media_type == "PHOTO" and is_video:
                continue
            if media_type == "VIDEO" and not is_video:
                continue

            yield _build_item(item, infos.get(item.media_key), is_video)
            count += 1
            if progress_cb:
                progress_cb(count)

        page_id = resp.data.next_page_id
        if not page_id or page_id in seen_pages:
            return
        seen_pages.add(page_id)


# ── Public API: write (destructive — used only by the verified-delete path) ───

def make_api_client(cookies_path: Path, account_index: int = 0):
    """Create a gpwc.Client for write calls; raises RuntimeError on bad cookies."""
    return _make_client(cookies_path, account_index)


def move_to_trash(api_client, dedup_keys: list[str]) -> tuple[bool, str]:
    """Move items to the Google Photos trash (recoverable for 30 days).

    The batchexecute write RPCs frequently answer with an empty body, so the
    returned success flag alone is not proof. Always confirm with
    media_in_trash() before considering an item gone.
    """
    from gpwc import payloads  # type: ignore

    try:
        resp = payloads.MoveToTrash(list(dedup_keys)).execute(api_client)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)

    # `success` is False when the response body is empty/falsy, which happens
    # for successful writes too; treat "no exception" as "maybe done".
    return bool(resp.success or resp.data is not None), ""


_VERIFY_CHUNK = 10  # GetItemInfo payloads per HTTP request


def media_in_trash(api_client, media_keys: list[str]) -> dict[str, bool]:
    """Return {media_key: is_in_trash} using batched GetItemInfo calls.

    Kept for reference: on a real account the ItemInfo parser can come back
    without `trash_timestamp`, which made every deletion look like a failure.
    trash_contains() is what the job actually uses.
    """
    from gpwc import payloads  # type: ignore

    result: dict[str, bool] = {}
    for i in range(0, len(media_keys), _VERIFY_CHUNK):
        chunk = media_keys[i : i + _VERIFY_CHUNK]
        try:
            responses = api_client.send_api_request(
                [payloads.GetItemInfo(key) for key in chunk]
            )
        except Exception:  # noqa: BLE001
            continue
        for key, resp in zip(chunk, responses):
            if resp.success and resp.data is not None:
                result[key] = bool(getattr(resp.data, "trash_timestamp", None))
    return result


def trash_contains(
    api_client, media_keys: list[str], max_pages: int = 200
) -> set[str]:
    """Return the subset of `media_keys` that are currently in the trash.

    The trash listing is the only reliable proof that a deletion happened: it
    parses independently of GetItemInfo and was verified against a real account
    (the item appeared on the first page right after MoveToTrash).
    """
    from gpwc import payloads  # type: ignore

    wanted = set(media_keys)
    found: set[str] = set()
    page_id = None
    for _ in range(max_pages):
        resp = payloads.GetTrashPage(page_id=page_id).execute(api_client)
        if not resp.success or not resp.data or not resp.data.items:
            break
        page_keys = {item.media_key for item in resp.data.items if item.media_key}
        found |= page_keys & wanted
        if found >= wanted:
            break
        page_id = resp.data.next_page_id
        if not page_id:
            break
    return found
