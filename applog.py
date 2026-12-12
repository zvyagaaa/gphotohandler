"""Plain-text run log on disk.

The GUI log pane disappears together with the window, which makes a crash
impossible to diagnose afterwards. Everything that reaches the pane is mirrored
here, together with uncaught exceptions and the parameters of each run.

Location: ~/.gphotohandler/gphotohandler.log, rotated at 5 MB (3 backups kept).
"""

from __future__ import annotations

import logging
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR_NAME = ".gphotohandler"
LOG_FILE_NAME = "gphotohandler.log"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3

_FORMAT = "%(asctime)s  %(levelname)-7s %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_lock = threading.Lock()
_logger: logging.Logger | None = None
_path: Path | None = None


def default_log_dir() -> Path:
    return Path.home() / LOG_DIR_NAME


def setup(
    log_dir: Path | None = None,
    max_bytes: int = MAX_BYTES,
    backup_count: int = BACKUP_COUNT,
) -> Path:
    """Open the log file (idempotent) and return its path."""
    global _logger, _path
    with _lock:
        if _logger is not None and _path is not None:
            return _path

        directory = Path(log_dir) if log_dir else default_log_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            directory = Path.cwd()

        logger = logging.getLogger("gphotohandler")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

        path = directory / LOG_FILE_NAME
        handler: logging.Handler
        try:
            handler = RotatingFileHandler(
                path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
            )
        except OSError:
            path = Path.cwd() / LOG_FILE_NAME
            handler = logging.FileHandler(path, encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
        logger.addHandler(handler)

        _logger, _path = logger, path

    log(f"--- session start: Python {sys.version.split()[0]}, {sys.platform} ---")
    log(f"log file: {path}")
    return path


def reset() -> None:
    """Close the handler (used by tests and by a clean shutdown)."""
    global _logger, _path
    with _lock:
        if _logger is not None:
            for handler in list(_logger.handlers):
                _logger.removeHandler(handler)
                handler.close()
        _logger, _path = None, None


def path() -> Path | None:
    return _path


def log(message: str, level: int = logging.INFO) -> None:
    if _logger is None:
        return
    try:
        _logger.log(level, message)
    except Exception:  # noqa: BLE001 — logging must never break the app
        pass


def warning(message: str) -> None:
    log(message, logging.WARNING)


def error(message: str) -> None:
    log(message, logging.ERROR)


def exception(exc_type, exc, tb, context: str = "") -> None:
    """Record an uncaught exception with its traceback."""
    if _logger is None:
        return
    where = f" [{context}]" if context else ""
    text = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
    try:
        _logger.error("unhandled exception%s: %s\n%s", where, exc, text)
    except Exception:  # noqa: BLE001
        pass


def install_hooks() -> None:
    """Route exceptions from threads and the main thread into the log file."""
    previous_sys_hook = sys.excepthook

    def sys_hook(exc_type, exc, tb) -> None:
        exception(exc_type, exc, tb, context="main thread")
        previous_sys_hook(exc_type, exc, tb)

    sys.excepthook = sys_hook

    def thread_hook(args) -> None:
        exception(args.exc_type, args.exc_value, args.exc_traceback,
                  context=f"thread {getattr(args.thread, 'name', '?')}")

    threading.excepthook = thread_hook  # type: ignore[assignment]
