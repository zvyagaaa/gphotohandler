"""Google Photos Downloader — Tkinter GUI.

Layout:
  ┌─ Account ────────────────────────────────────────────┐
  │  Status label              [Login / Re-authenticate] │
  ├─ Source ─────────────────────────────────────────────┤
  │  ● All Photos                                        │
  │  ○ Specific Album  [dropdown ▼]  [Refresh Albums]    │
  ├─ Filters ────────────────────────────────────────────┤
  │  Date from  [YYYY-MM-DD]  to  [YYYY-MM-DD]           │
  │  Media type  [All ▼]                                 │
  ├─ Destination ────────────────────────────────────────┤
  │  [path entry                              ] [Browse] │
  ├─ Controls ───────────────────────────────────────────┤
  │  [  Start Download  ]          [  Cancel  ]          │
  ├─ Progress ───────────────────────────────────────────┤
  │  ████████░░░░░░░  42 / 150                           │
  │  Current: IMG_20230812.jpg                           │
  │  ┌─ Log ─────────────────────────────────────────┐   │
  │  │ 17:23:01  Downloaded: IMG_20230812.jpg         │   │
  │  └───────────────────────────────────────────────┘   │
  └──────────────────────────────────────────────────────┘
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime, date
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import applog
import auth
import client as gphotos_client
import downloader


# ── Constants ─────────────────────────────────────────────────────────────────

APP_TITLE = "Google Photos Downloader"
WIN_WIDTH = 620
WIN_HEIGHT = 760

_ALBUM_PLACEHOLDER = "— select an album —"

_DELETE_WARNING = (
    "After each download the file is checked (size, signature, SHA-256). Only files "
    "that pass every check are moved to the Google Photos trash — they stay there "
    "for 30 days, so a mistake is recoverable only from the trash.\n\n"
    "Files that are already on disk from earlier runs have no recorded hash, so "
    "they are re-downloaded once to compare SHA-256 with Google's copy. That can "
    "be as much traffic as the library itself.\n\n"
    "Anything that fails verification stays untouched on Google.\n\n"
    "Enable deleting from Google Photos?"
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ts_from_date_str(s: str, end_of_day: bool = False) -> int | None:
    """Parse 'YYYY-MM-DD' → epoch seconds, or None if blank/invalid."""
    s = s.strip()
    if not s:
        return None
    try:
        d = date.fromisoformat(s)
        if end_of_day:
            return int(datetime(d.year, d.month, d.day, 23, 59, 59).timestamp())
        return int(datetime(d.year, d.month, d.day, 0, 0, 0).timestamp())
    except ValueError:
        return None


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _fmt_duration(seconds: float | None) -> str:
    """3700 -> '1h 01m', 95 -> '1m', 30 -> '30s'."""
    if not seconds or seconds <= 0:
        return "—"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


# ── Main application ──────────────────────────────────────────────────────────

class App(tk.Tk):
    def __init__(self, log_dir: Path | None = None) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.resizable(True, True)
        self.minsize(WIN_WIDTH, WIN_HEIGHT)

        # State
        self._albums: list[gphotos_client.Album] = []
        self._accounts: list[dict] = []
        self._progress_queue: queue.Queue = queue.Queue()
        self._cancel_event: threading.Event = threading.Event()
        self._job_thread: threading.Thread | None = None
        self._inhibit_proc: subprocess.Popen | None = None

        self._log_path = applog.setup(log_dir)
        applog.install_hooks()
        applog.log(f"working directory: {Path.cwd()}")
        applog.log(f"authenticated: {auth.is_authenticated()}")

        self._build_ui()
        self._refresh_auth_status()
        self.after(200, self._poll_progress)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._log_line(f"Log file: {self._log_path}")

    def report_callback_exception(self, exc, val, tb) -> None:  # type: ignore[override]
        """Tk swallows callback errors into stderr; keep them on disk too."""
        applog.exception(exc, val, tb, context="tk callback")
        self._log_line(f"INTERNAL ERROR: {val}")
        try:
            messagebox.showerror("Internal error", f"{val}\n\nDetails: {self._log_path}")
        except Exception:  # noqa: BLE001
            pass

    def _on_close(self) -> None:
        """Clean up inhibitor and exit when the window is closed."""
        applog.log("window closed by the user")
        self._cancel_event.set()
        self._stop_inhibit()
        self.destroy()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 4}

        # ── Account ──────────────────────────────────────────────────────────
        account_frame = ttk.LabelFrame(self, text="Account")
        account_frame.pack(fill="x", **pad)

        self._auth_status_var = tk.StringVar(value="Checking…")
        ttk.Label(account_frame, textvariable=self._auth_status_var).pack(
            side="left", padx=8, pady=6
        )
        self._login_btn = ttk.Button(
            account_frame, text="Login / Re-authenticate", command=self._on_login
        )
        self._login_btn.pack(side="right", padx=8, pady=6)

        ttk.Button(
            account_frame, text="Switch account", command=self._on_switch_account
        ).pack(side="right", padx=(4, 0), pady=6)

        self._account_combo = ttk.Combobox(account_frame, state="readonly", width=30)
        self._account_combo.pack(side="left", padx=(4, 4), pady=6)
        self._account_combo.bind("<<ComboboxSelected>>", self._on_account_chosen)

        # ── Source ────────────────────────────────────────────────────────────
        source_frame = ttk.LabelFrame(self, text="Source")
        source_frame.pack(fill="x", **pad)

        self._source_var = tk.StringVar(value="all")
        ttk.Radiobutton(
            source_frame,
            text="All Photos",
            variable=self._source_var,
            value="all",
            command=self._on_source_change,
        ).grid(row=0, column=0, sticky="w", padx=8, pady=4)

        ttk.Radiobutton(
            source_frame,
            text="Specific Album",
            variable=self._source_var,
            value="album",
            command=self._on_source_change,
        ).grid(row=1, column=0, sticky="w", padx=8, pady=4)

        self._album_var = tk.StringVar(value=_ALBUM_PLACEHOLDER)
        self._album_combo = ttk.Combobox(
            source_frame,
            textvariable=self._album_var,
            state="disabled",
            width=34,
        )
        self._album_combo.grid(row=1, column=1, padx=4, pady=4, sticky="w")

        self._refresh_albums_btn = ttk.Button(
            source_frame,
            text="Refresh Albums",
            command=self._on_refresh_albums,
            state="disabled",
        )
        self._refresh_albums_btn.grid(row=1, column=2, padx=4, pady=4)

        source_frame.columnconfigure(1, weight=1)

        # ── Filters ───────────────────────────────────────────────────────────
        filter_frame = ttk.LabelFrame(self, text="Filters")
        filter_frame.pack(fill="x", **pad)

        ttk.Label(filter_frame, text="Date from").grid(
            row=0, column=0, padx=8, pady=4, sticky="w"
        )
        self._date_from_var = tk.StringVar()
        ttk.Entry(filter_frame, textvariable=self._date_from_var, width=14).grid(
            row=0, column=1, padx=4, pady=4, sticky="w"
        )
        ttk.Label(filter_frame, text="to").grid(row=0, column=2, padx=4)
        self._date_to_var = tk.StringVar()
        ttk.Entry(filter_frame, textvariable=self._date_to_var, width=14).grid(
            row=0, column=3, padx=4, pady=4, sticky="w"
        )
        ttk.Label(filter_frame, text="(YYYY-MM-DD, leave blank for no limit)").grid(
            row=0, column=4, padx=8, pady=4, sticky="w"
        )

        ttk.Label(filter_frame, text="Media type").grid(
            row=1, column=0, padx=8, pady=4, sticky="w"
        )
        self._media_type_var = tk.StringVar(value="All")
        ttk.Combobox(
            filter_frame,
            textvariable=self._media_type_var,
            values=["All", "Photos only", "Videos only"],
            state="readonly",
            width=14,
        ).grid(row=1, column=1, padx=4, pady=4, sticky="w")

        # ── Destination ───────────────────────────────────────────────────────
        dest_frame = ttk.LabelFrame(self, text="Destination Folder")
        dest_frame.pack(fill="x", **pad)

        self._dest_var = tk.StringVar()
        ttk.Entry(dest_frame, textvariable=self._dest_var).pack(
            side="left", fill="x", expand=True, padx=8, pady=6
        )
        ttk.Button(dest_frame, text="Browse…", command=self._on_browse).pack(
            side="right", padx=8, pady=6
        )

        # ── After download (optional, destructive) ────────────────────────────
        after_frame = ttk.LabelFrame(self, text="After Download (optional)")
        after_frame.pack(fill="x", **pad)

        self._delete_after_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            after_frame,
            text="Delete from Google Photos once a download is verified (moves to Trash)",
            variable=self._delete_after_var,
            command=self._on_delete_toggle,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=8, pady=(6, 2))

        self._double_check_var = tk.BooleanVar(value=False)
        self._double_check_chk = ttk.Checkbutton(
            after_frame,
            text="Re-check fresh downloads by SHA-256 too (2× traffic; files already on disk are always re-checked)",
            variable=self._double_check_var,
            state="disabled",
        )
        self._double_check_chk.grid(
            row=1, column=0, columnspan=2, sticky="w", padx=(26, 8), pady=0
        )

        self._delete_videos_var = tk.BooleanVar(value=False)
        self._delete_videos_chk = ttk.Checkbutton(
            after_frame,
            text="Also delete videos (=dv is a Google transcode, not the original)",
            variable=self._delete_videos_var,
            state="disabled",
        )
        self._delete_videos_chk.grid(
            row=2, column=0, columnspan=2, sticky="w", padx=(26, 8), pady=(0, 6)
        )

        # ── Controls ──────────────────────────────────────────────────────────
        ctrl_frame = ttk.Frame(self)
        ctrl_frame.pack(fill="x", padx=10, pady=6)

        self._start_btn = ttk.Button(
            ctrl_frame, text="Start Download", command=self._on_start
        )
        self._start_btn.pack(side="left", padx=4)

        self._cancel_btn = ttk.Button(
            ctrl_frame, text="Cancel", command=self._on_cancel, state="disabled"
        )
        self._cancel_btn.pack(side="left", padx=4)

        ttk.Button(ctrl_frame, text="Open log", command=self._on_open_log).pack(
            side="right", padx=4
        )
        self._workers_var = tk.StringVar(value="3")
        ttk.Combobox(
            ctrl_frame,
            textvariable=self._workers_var,
            values=["1", "2", "3", "4", "5", "6", "7", "8"],
            width=3,
            state="readonly",
        ).pack(side="right", padx=(4, 2))
        ttk.Label(ctrl_frame, text="parallel:").pack(side="right", padx=(8, 0))

        # ── Progress ──────────────────────────────────────────────────────────
        prog_frame = ttk.LabelFrame(self, text="Progress")
        prog_frame.pack(fill="both", expand=True, **pad)

        self._progress_var = tk.DoubleVar(value=0.0)
        self._progress_bar = ttk.Progressbar(
            prog_frame,
            variable=self._progress_var,
            maximum=100.0,
            mode="determinate",
        )
        self._progress_bar.pack(fill="x", padx=8, pady=(8, 2))

        self._progress_label_var = tk.StringVar(value="")
        ttk.Label(prog_frame, textvariable=self._progress_label_var).pack(
            anchor="w", padx=8, pady=2
        )

        self._current_file_var = tk.StringVar(value="")
        ttk.Label(
            prog_frame,
            textvariable=self._current_file_var,
            foreground="gray",
        ).pack(anchor="w", padx=8, pady=2)

        log_frame = ttk.Frame(prog_frame)
        log_frame.pack(fill="both", expand=True, padx=8, pady=(4, 8))

        self._log = tk.Text(
            log_frame, height=10, state="disabled", wrap="word", relief="sunken",
            background="#1e1e1e", foreground="#d4d4d4", font=("Courier", 9),
        )
        scrollbar = ttk.Scrollbar(log_frame, command=self._log.yview)
        self._log.configure(yscrollcommand=scrollbar.set)
        self._log.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    # ── Auth ──────────────────────────────────────────────────────────────────

    def _refresh_auth_status(self) -> None:
        if auth.is_authenticated():
            self._auth_status_var.set("● Logged in")
            self._refresh_accounts_async()
        else:
            self._auth_status_var.set("○ Not logged in")

    def _on_login(self) -> None:
        self._auth_status_var.set("Opening browser…")
        self._login_btn.config(state="disabled")
        auth.do_login(
            on_complete=lambda: self.after(0, self._on_login_complete),
            on_error=lambda msg: self.after(0, lambda: self._on_login_error(msg)),
        )

    def _on_login_complete(self) -> None:
        self._auth_status_var.set("● Logged in")
        self._login_btn.config(state="normal")
        self._log_line("Authenticated successfully.")
        self._refresh_accounts_async()

    def _on_login_error(self, msg: str) -> None:
        self._auth_status_var.set("○ Login failed")
        self._login_btn.config(state="normal")
        self._log_line(f"Login error: {msg}")
        messagebox.showerror("Login failed", msg)

    # ── Accounts ──────────────────────────────────────────────────────────────

    def _on_switch_account(self) -> None:
        """Add another Google account to the same Chromium profile."""
        if not auth.is_authenticated():
            self._on_login()
            return
        self._accounts_before_switch = len(self._accounts)
        self._log_line("Opening the Google account chooser — sign in, then close the browser window")
        self._auth_status_var.set("Switching account…")
        self._login_btn.config(state="disabled")
        auth.do_login(
            on_complete=lambda: self.after(0, self._on_switch_complete),
            on_error=lambda msg: self.after(0, lambda: self._on_login_error(msg)),
            add_account=True,
        )

    def _on_switch_complete(self) -> None:
        self._login_btn.config(state="normal")
        self._auth_status_var.set("● Logged in")
        self._log_line("Browser closed — saving the session and detecting accounts…")
        self._refresh_accounts_async(select_last=True)

    def _refresh_accounts_async(self, select_last: bool = False) -> None:
        def work() -> None:
            try:
                found = auth.refresh_accounts()
            except Exception as exc:  # noqa: BLE001
                self.after(0, lambda: self._log_line(f"Account detection failed: {exc}"))
                return
            self.after(0, lambda: self._apply_accounts(found, select_last))

        threading.Thread(target=work, name="account-detect", daemon=True).start()

    def _apply_accounts(self, found: list[dict], select_last: bool) -> None:
        self._accounts = [dict(account) for account in found]
        labels = [str(account.get("email") or "account") for account in found]
        self._account_combo["values"] = labels
        if not found:
            self._log_line("No Google accounts detected in the saved session.")
            return

        index = found[-1]["index"] if select_last else auth.selected_account_index()
        if index not in {account["index"] for account in found}:
            index = found[0]["index"]

        position = next(
            (pos for pos, account in enumerate(found) if account["index"] == index), 0
        )
        self._account_combo.current(position)
        auth.save_accounts({"accounts": self._accounts, "selected": index})
        self._log_line(
            f"Accounts: {', '.join(labels)} — using {labels[position]} (/u/{index}/)"
        )
        if select_last and len(found) <= getattr(self, "_accounts_before_switch", 0):
            self._log_line(
                "No new account appeared — the browser was probably closed before signing in. "
                "Try Switch account again and finish the sign-in."
            )

    def _current_account(self) -> tuple[int, str]:
        accounts = self._accounts or auth.load_accounts().get("accounts", [])
        position = self._account_combo.current()
        if accounts and 0 <= position < len(accounts):
            account = accounts[position]
            return int(account["index"]), str(account.get("email") or "")
        return auth.selected_account_index(), auth.selected_account_email()

    def _on_account_chosen(self, _event=None) -> None:
        accounts = self._accounts or auth.load_accounts().get("accounts", [])
        position = self._account_combo.current()
        if not (0 <= position < len(accounts)):
            return
        account = accounts[position]
        auth.set_selected_account_index(int(account["index"]))
        self._log_line(
            f"Switched to {account.get('email')} (/u/{account['index']}/)"
        )

    # ── Source ────────────────────────────────────────────────────────────────

    def _on_source_change(self) -> None:
        if self._source_var.get() == "album":
            self._album_combo.config(state="readonly")
            self._refresh_albums_btn.config(state="normal")
        else:
            self._album_combo.config(state="disabled")
            self._refresh_albums_btn.config(state="disabled")

    def _on_refresh_albums(self) -> None:
        if not auth.is_authenticated():
            messagebox.showwarning("Not logged in", "Please log in first.")
            return
        self._refresh_albums_btn.config(state="disabled", text="Loading…")
        self._log_line("Fetching albums…")
        account_index, _email = self._current_account()
        threading.Thread(
            target=self._fetch_albums_thread, args=(account_index,), daemon=True
        ).start()

    def _fetch_albums_thread(self, account_index: int = 0) -> None:
        try:
            albums = gphotos_client.list_albums(
                auth.COOKIES_PATH, account_index=account_index
            )
            self.after(0, lambda: self._on_albums_loaded(albums))
        except Exception as exc:  # noqa: BLE001
            self.after(0, lambda: self._on_albums_error(str(exc)))

    def _on_albums_loaded(self, albums: list[gphotos_client.Album]) -> None:
        self._albums = albums
        names = [f"{a.title} ({a.item_count})" for a in albums]
        self._album_combo["values"] = names
        if names:
            self._album_var.set(names[0])
        self._refresh_albums_btn.config(state="normal", text="Refresh Albums")
        self._log_line(f"Found {len(albums)} album(s).")

    def _on_albums_error(self, msg: str) -> None:
        self._refresh_albums_btn.config(state="normal", text="Refresh Albums")
        self._log_line(f"Error loading albums: {msg}")
        messagebox.showerror("Album error", msg)

    # ── Destination ───────────────────────────────────────────────────────────

    def _on_browse(self) -> None:
        path = filedialog.askdirectory(title="Select destination folder")
        if path:
            self._dest_var.set(path)

    # ── Log file ──────────────────────────────────────────────────────────────

    def _on_open_log(self) -> None:
        target = Path(self._log_path) if self._log_path else None
        if target is None or not target.exists():
            messagebox.showinfo("Log file", f"Nothing logged yet.\nExpected at: {target}")
            return
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:  # noqa: BLE001
            messagebox.showinfo("Log file", f"{target}\n\n({exc})")

    # ── After-download options ────────────────────────────────────────────────

    def _on_delete_toggle(self) -> None:
        state = "normal" if self._delete_after_var.get() else "disabled"
        self._double_check_chk.config(state=state)
        self._delete_videos_chk.config(state=state)

    # ── Download ──────────────────────────────────────────────────────────────

    def _on_start(self) -> None:
        if not auth.is_authenticated():
            messagebox.showwarning("Not logged in", "Please log in before downloading.")
            return

        dest_str = self._dest_var.get().strip()
        if not dest_str:
            messagebox.showwarning("No destination", "Please choose a destination folder.")
            return
        dest_dir = Path(dest_str)

        ok, space_message = downloader.check_destination(dest_dir)
        applog.log(f"destination check: {space_message}")
        if not ok:
            messagebox.showerror("Destination problem", space_message)
            return

        # Validate date entries (if filled in).
        from_str = self._date_from_var.get().strip()
        to_str = self._date_to_var.get().strip()
        if from_str and _ts_from_date_str(from_str) is None:
            messagebox.showerror("Invalid date", f"Date from '{from_str}' is not YYYY-MM-DD.")
            return
        if to_str and _ts_from_date_str(to_str) is None:
            messagebox.showerror("Invalid date", f"Date to '{to_str}' is not YYYY-MM-DD.")
            return

        start_ts = _ts_from_date_str(from_str) if from_str else None
        end_ts = _ts_from_date_str(to_str, end_of_day=True) if to_str else None

        mt_label = self._media_type_var.get()
        media_type_map = {"All": "ALL", "Photos only": "PHOTO", "Videos only": "VIDEO"}
        media_type = media_type_map.get(mt_label, "ALL")

        delete_after = bool(self._delete_after_var.get())
        double_check = bool(self._double_check_var.get())
        delete_videos = bool(self._delete_videos_var.get())
        try:
            workers = max(1, min(int(self._workers_var.get()), 8))
        except (TypeError, ValueError):
            workers = 1

        if delete_after:
            warning = _DELETE_WARNING
            if not delete_videos:
                warning += "\n\nVideos will be downloaded but kept on Google."
            if not messagebox.askyesno(
                "Delete from Google Photos",
                warning,
                icon="warning",
                default="no",
            ):
                return

        # Determine source (and the album key, if any).
        is_album = self._source_var.get() == "album"
        album_key: str | None = None
        if is_album:
            album_label = self._album_var.get()
            if album_label == _ALBUM_PLACEHOLDER:
                messagebox.showwarning("No album selected", "Please select an album.")
                return
            # Find album_media_key by matching the displayed label.
            try:
                idx = list(self._album_combo["values"]).index(album_label)
                album_key = self._albums[idx].media_key
            except (ValueError, IndexError):
                messagebox.showerror("Album error", "Could not find the selected album.")
                return

        # Continue an interrupted run of the *same* selection: the listing is
        # ordered by date, so a saved date is enough to pick up where it stopped.
        # The account is part of that selection — two accounts have different
        # libraries, so their bookmarks must not be mixed.
        account_index, account_email = self._current_account()
        state_meta: dict | None = None
        resume_ts: int | None = None
        previous_state: dict | None = None
        if not is_album:
            state_meta = {
                "source": "library",
                "account": f"{account_email or '-'}|{account_index}",
                "start_ts": start_ts,
                "end_ts": end_ts,
                "media_type": media_type,
            }
            previous_state = downloader.read_resume_state(dest_dir)
            if previous_state:
                if previous_state.get("meta") == state_meta:
                    resume_ts = int(previous_state["frontier_ts"])
                else:
                    downloader.clear_resume_state(dest_dir)
                    self._log_line("Saved bookmark ignored — the selection changed.")

        if is_album:
            items_iter = gphotos_client.list_album_media(
                auth.COOKIES_PATH,
                album_media_key=album_key,
                media_type=media_type,
                cancel_event=self._cancel_event,
                account_index=account_index,
            )
        else:
            items_iter = gphotos_client.list_all_media(
                auth.COOKIES_PATH,
                start_ts=start_ts,
                end_ts=end_ts,
                media_type=media_type,
                cancel_event=self._cancel_event,
                resume_ts=resume_ts,
                account_index=account_index,
            )

        # Clear progress UI and start.
        self._cancel_event.clear()
        self._total_items: int = 0  # set when enum_done arrives
        self._progress_var.set(0.0)
        self._progress_label_var.set("Starting…")
        self._current_file_var.set("")
        self._start_btn.config(state="disabled")
        self._cancel_btn.config(state="normal")
        self._log_line("─" * 50)
        self._log_line(f"Starting download → {dest_dir}")
        self._log_line(f"Destination: {space_message}")
        applog.log(
            f"run start: source={'album' if is_album else 'all'}, album={album_key or '-'}, "
            f"account={account_email or '-'} (/u/{account_index}/), "
            f"dates={from_str or '-'}..{to_str or '-'}, media={media_type}, "
            f"delete={delete_after}, delete_videos={delete_videos}, "
            f"double_check={double_check}, workers={workers}, "
            f"resume_ts={resume_ts}, dest={dest_dir}"
        )
        if resume_ts and previous_state:
            self._log_line(
                f"Resuming from {date.fromtimestamp(resume_ts).isoformat()} "
                f"({previous_state.get('processed', 0)} item(s) already processed)"
            )
        if delete_after:
            self._log_line(
                "Deletion ON — verified files are moved to the Google Photos trash"
                + (" (videos included)" if delete_videos else " (photos only)")
                + ("; SHA-256 double check" if double_check else "")
            )

        self._start_inhibit()
        self._job_thread = threading.Thread(
            target=downloader.run_download_job,
            kwargs={
                "cookies_path": auth.COOKIES_PATH,
                "items": items_iter,
                "dest_dir": dest_dir,
                "progress_queue": self._progress_queue,
                "cancel_event": self._cancel_event,
                "delete_after": delete_after,
                "delete_videos": delete_videos,
                "double_check": double_check,
                "state_meta": state_meta,
                "workers": workers,
                "account_index": account_index,
                "account_email": account_email,
            },
            daemon=True,
        )
        self._job_thread.start()

    def _start_inhibit(self) -> None:
        """Ask systemd to block sleep/idle for the duration of the download."""
        try:
            self._inhibit_proc = subprocess.Popen(
                [
                    "systemd-inhibit",
                    "--what=sleep:idle",
                    "--who=Google Photos Downloader",
                    "--why=Download in progress",
                    "--mode=block",
                    "sleep", "infinity",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            self._inhibit_proc = None  # systemd-inhibit not available

    def _stop_inhibit(self) -> None:
        """Release the sleep inhibitor lock."""
        if self._inhibit_proc is not None:
            self._inhibit_proc.terminate()
            self._inhibit_proc = None

    def _on_cancel(self) -> None:
        self._cancel_event.set()
        self._cancel_btn.config(state="disabled")
        self._log_line("Cancelling…")

    # ── Progress polling ──────────────────────────────────────────────────────

    def _poll_progress(self) -> None:
        try:
            while True:
                msg = self._progress_queue.get_nowait()
                self._handle_progress(msg)
        except queue.Empty:
            pass
        self.after(200, self._poll_progress)

    def _handle_progress(self, msg: dict) -> None:
        phase = msg.get("phase")

        if phase == "dl":
            done = msg["done"]
            enumerated = msg["enumerated"]
            skipped = msg["skipped"]
            errors = msg["errors"]
            status = msg["status"]
            current = msg["current"]

            processed = done + skipped + errors
            if self._total_items:
                # Enumeration finished — show a real filling bar.
                pct = min(100.0, 100.0 * processed / self._total_items)
                remaining = max(0, self._total_items - processed)
                self._progress_bar.stop()
                self._progress_bar.config(mode="determinate")
                self._progress_var.set(pct)
            else:
                remaining = -1
                self._progress_bar.config(mode="indeterminate")
                self._progress_bar.start(10)

            parts = []
            if remaining >= 0:
                parts.append(f"left {remaining}/{self._total_items}")
                eta = msg.get("eta")
                if eta:
                    parts.append(f"eta ~{_fmt_duration(eta)}")
                rate = msg.get("rate") or 0.0
                if rate > 0:
                    parts.append(f"{rate * 60:.1f}/min")
            else:
                parts.append(f"seen {enumerated}")
            parts += [
                f"done {done}",
                f"skip {skipped}",
                f"cmp {msg.get('compared', 0)}",
                f"del {msg.get('trashed', 0)}",
                f"err {errors}",
            ]
            self._progress_label_var.set(" · ".join(parts))
            if current:
                self._current_file_var.set(f"↳ {current}")
            self._log_line(status)

        elif phase == "trash":
            moved = msg.get("trashed", 0)
            failed = msg.get("failed", 0)
            reason = msg.get("reason", "")
            if reason and not moved:
                self._log_line(f"TRASH: {moved} moved, {failed} failed — {reason}")
            else:
                self._log_line(f"TRASH: {moved} moved to Google Trash, {failed} failed")

        elif phase == "enum_done":
            n = msg["enumerated"]
            self._total_items = n
            self._progress_bar.stop()
            self._progress_bar.config(mode="determinate")
            if n == 0:
                self._progress_label_var.set("No items found for this selection.")
                self._log_line("Enumeration complete — nothing to download.")
            else:
                self._log_line(f"Enumeration complete — {n} items found. Downloading remaining…")

        elif phase == "enum_error":
            n = msg["enumerated"]
            err = msg["error"]
            self._log_line(f"Enumeration stopped after {n} items: {err}")
            self._progress_label_var.set(f"Enumeration error after {n} items — see log")

        elif phase == "done":
            self._stop_inhibit()
            self._progress_bar.stop()
            self._progress_bar.config(mode="determinate")
            cancelled = msg.get("cancelled", False)
            done = msg.get("done", 0)
            skipped = msg.get("skipped", 0)
            errors = msg.get("errors", 0)
            trashed = msg.get("trashed", 0)
            trash_errors = msg.get("trash_errors", 0)
            delete_skipped = msg.get("delete_skipped", 0)
            disabled = msg.get("deletion_disabled") or ""
            fatal = msg.get("fatal_error")
            if fatal:
                self._progress_label_var.set(f"Failed: {fatal}")
                self._log_line(f"FATAL ERROR: {fatal}")
                messagebox.showerror("Download failed", fatal)
            elif cancelled:
                self._progress_label_var.set(
                    f"Cancelled — downloaded {done}, skipped {skipped}, "
                    f"errors {errors}, deleted on Google {trashed}."
                )
                self._log_line("Download cancelled.")
            else:
                self._progress_var.set(100.0)
                self._progress_label_var.set(
                    f"Done — downloaded {done}, skipped {skipped}, "
                    f"errors {errors}, deleted on Google {trashed}."
                )
                self._log_line("Download complete.")
            if trashed or trash_errors or delete_skipped:
                self._log_line(
                    f"Deletion: {trashed} moved to Google Trash, "
                    f"{trash_errors} failed, {delete_skipped} left on Google "
                    f"because verification did not pass."
                )
            applog.log(
                f"run finished: cancelled={cancelled}, done={done}, skipped={skipped}, "
                f"errors={errors}, trashed={trashed}, trash_errors={trash_errors}, "
                f"delete_skipped={delete_skipped}, fatal={fatal!r}"
            )
            if disabled:
                self._log_line(f"Deletion stopped: {disabled}")
            self._current_file_var.set("")
            self._start_btn.config(state="normal")
            self._cancel_btn.config(state="disabled")

    # ── Log ───────────────────────────────────────────────────────────────────

    def _log_line(self, text: str) -> None:
        self._log.config(state="normal")
        self._log.insert("end", f"[{_now_str()}] {text}\n")
        self._log.see("end")
        self._log.config(state="disabled")
        applog.log(text)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    app.mainloop()
