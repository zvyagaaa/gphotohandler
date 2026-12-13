"""Authentication helpers: launch a persistent Chrome context, wait for Google
login, then export cookies in Netscape format for use by gpwc.Client.

One Chromium profile can hold several Google accounts at once: Google addresses
them as photos.google.com/u/0/, /u/1/, /u/2/ ... and gpwc takes the same number as
`account_index`. The chosen one is remembered in accounts.json.
"""

from __future__ import annotations

import json
import re
import time
import threading
from pathlib import Path
from typing import Callable

CONFIG_DIR = Path.home() / ".gphotohandler"
CHROME_PROFILE_DIR = CONFIG_DIR / "chrome_profile"
COOKIES_PATH = CONFIG_DIR / "cookies.txt"
ACCOUNTS_PATH = CONFIG_DIR / "accounts.json"

GOOGLE_PHOTOS_URL = "https://photos.google.com"
# Even with a live session this URL makes Google show the account chooser.
_ACCOUNT_SLOT_RE = re.compile(r"/u/(\d+)/")
_LOGIN_TIMEOUT = 15 * 60  # the browser may stay open this long
ADD_ACCOUNT_URL = (
    "https://accounts.google.com/AddSession"
    "?continue=https%3A%2F%2Fphotos.google.com"
)


def is_authenticated() -> bool:
    """Return True if a cookies.txt file exists and is non-empty."""
    return COOKIES_PATH.exists() and COOKIES_PATH.stat().st_size > 50


def do_login(
    on_complete: Callable[[], None],
    on_error: Callable[[str], None],
    add_account: bool = False,
) -> None:
    """Open a visible Chrome window so the user can log in to Google Photos.

    With add_account=True Google is asked for the account chooser instead, so a
    second account can be added to the same profile.

    Runs in a daemon thread to avoid blocking the Tkinter event loop.
    Calls on_complete() on success or on_error(message) on failure.
    """
    thread = threading.Thread(
        target=_login_thread,
        args=(on_complete, on_error, add_account),
        daemon=True,
    )
    thread.start()


def _is_photos_url(url: str) -> bool:
    return (
        "photos.google.com" in url
        and "accounts.google.com" not in url
        and "myaccount.google.com" not in url
    )


def _account_slot(url: str) -> int | None:
    """Return N for photos.google.com/u/N/, or None."""
    match = _ACCOUNT_SLOT_RE.search(url or "")
    return int(match.group(1)) if match else None


def _login_thread(on_complete: Callable, on_error: Callable, add_account: bool = False) -> None:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        import applog  # local import: auth is imported before the log is set up

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cookies: list[dict] = []

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                str(CHROME_PROFILE_DIR),
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
                no_viewport=True,
            )
            try:
                # A persistent profile can restore the previous tabs; keep one so
                # the flow is predictable.
                for extra in ctx.pages[1:]:
                    try:
                        extra.close()
                    except Exception:  # noqa: BLE001
                        pass
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                target = ADD_ACCOUNT_URL if add_account else GOOGLE_PHOTOS_URL
                applog.log(f"login: opening {target}")
                page.goto(target, wait_until="domcontentloaded")

                deadline = time.monotonic() + _LOGIN_TIMEOUT
                last_url = ""
                while True:
                    if time.monotonic() > deadline:
                        raise RuntimeError(
                            f"the login window stayed open for {_LOGIN_TIMEOUT // 60} minutes"
                        )
                    try:
                        if page.is_closed():
                            break
                        url = page.url
                        cookies = ctx.cookies() or cookies
                    except Exception:  # noqa: BLE001 — the whole browser is gone
                        break
                    if url != last_url:
                        last_url = url
                        applog.log(f"login: {url[:140]}")

                    if add_account:
                        # The user is driving: pick the account (or add one) and
                        # close the window when done. Finishing automatically is
                        # unreliable because Google may bounce straight back to
                        # /u/0/ before anything is added.
                        pass
                    elif _is_photos_url(url):
                        break
                    time.sleep(1)

                try:
                    cookies = ctx.cookies() or cookies
                except Exception:  # noqa: BLE001
                    pass
            finally:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass

        if not cookies:
            raise RuntimeError("Browser was closed before login completed.")

        _save_netscape_cookies(cookies, COOKIES_PATH)
        on_complete()

    except Exception as exc:  # noqa: BLE001
        on_error(str(exc))


def _save_netscape_cookies(cookies: list[dict], path: Path) -> None:
    """Persist Playwright cookies as a Netscape HTTP Cookie File."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File\n"]
    for c in cookies:
        domain = c.get("domain", "")
        include_subdomain = "TRUE" if domain.startswith(".") else "FALSE"
        cookie_path = c.get("path", "/")
        secure = "TRUE" if c.get("secure", False) else "FALSE"
        raw_expires = c.get("expires", -1)
        expires = int(raw_expires) if raw_expires and raw_expires > 0 else 0
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(
            f"{domain}\t{include_subdomain}\t{cookie_path}\t"
            f"{secure}\t{expires}\t{name}\t{value}\n"
        )
    path.write_text("".join(lines), encoding="utf-8")


# ── Multiple accounts ─────────────────────────────────────────────────────────

def load_accounts() -> dict:
    """Return {"accounts": [{"index": int, "email": str}], "selected": int}."""
    try:
        data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        accounts = [
            account
            for account in data["accounts"]
            if isinstance(account, dict) and isinstance(account.get("index"), int)
        ]
        selected = data.get("selected", 0)
        if not isinstance(selected, int):
            selected = 0
        return {"accounts": accounts, "selected": selected}
    return {"accounts": [], "selected": 0}


def save_accounts(data: dict) -> None:
    try:
        ACCOUNTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        ACCOUNTS_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


def selected_account_index() -> int:
    accounts = load_accounts()
    selected = accounts.get("selected", 0)
    return selected if isinstance(selected, int) else 0


def selected_account_email() -> str:
    accounts = load_accounts()
    for account in accounts.get("accounts", []):
        if account.get("index") == accounts.get("selected", 0):
            return str(account.get("email") or "")
    return ""


def set_selected_account_index(index: int) -> None:
    data = load_accounts()
    data["selected"] = int(index)
    save_accounts(data)


def detect_accounts(max_index: int = 5) -> list[dict]:
    """Ask Google which accounts the saved cookies belong to (needs network).

    gpwc addresses accounts as /u/0/, /u/1/, ... — the same number the app uses
    as account_index.
    """
    accounts: list[dict] = []
    if not is_authenticated():
        return accounts
    try:
        from gpwc import Client  # type: ignore
    except Exception:  # noqa: BLE001
        return accounts

    for index in range(max_index):
        try:
            client = Client(str(COOKIES_PATH), log_level="ERROR", account_index=index)
            email = str(client.global_data.get("oPEP7c") or "").strip()
        except Exception:  # noqa: BLE001
            if index == 0:
                break
            continue
        accounts.append({"index": index, "email": email or f"account {index}"})
    return accounts


def refresh_accounts(max_index: int = 5) -> list[dict]:
    """Detect accounts and keep the previous selection when it still exists."""
    previous = selected_account_index()
    found = detect_accounts(max_index)
    indexes = {account["index"] for account in found}
    if previous in indexes:
        selected = previous
    else:
        selected = found[0]["index"] if found else 0
    save_accounts({"accounts": found, "selected": selected})
    return found