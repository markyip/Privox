"""Safe reads and writes of .user_prefs.json, which several Privox processes share.

The tray app, the inference worker and the Settings window all write this file. Writes swap in
a finished file, so nobody can read a half-written or empty one, and read-modify-write runs
under a lock file, so two processes cannot overwrite each other's changes.
"""

from __future__ import annotations

import contextlib
import json
import os
import time

LOCK_TIMEOUT_S = 5.0
_REPLACE_TRIES = 40


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextlib.contextmanager
def _locked(path: str):
    """Hold <path>.lock. Closing the file releases it, also when a process dies."""
    with open(path + ".lock", "a+b") as f:
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        while not _try_lock(f):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{path} is locked by another process")
            time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _write(path: str, prefs: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=4)
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows refuses while another process has the file open for reading.
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.025)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def update(path: str, updater, replace_invalid: bool = False) -> None:
    """Apply updater(prefs) to the file. An unreadable file is left alone unless replace_invalid."""
    with _locked(path):
        prefs: dict = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8-sig") as f:
                    raw = f.read()
                prefs = json.loads(raw) if raw.strip() else {}
                if not isinstance(prefs, dict):
                    raise ValueError("not a JSON object")
            except ValueError:
                if not replace_invalid:
                    raise
                prefs = {}
        updater(prefs)
        _write(path, prefs)


def save_settings(path: str, settings: dict) -> None:
    """Save the Settings window's values, keeping usage dates other processes wrote meanwhile."""

    def _apply(prefs: dict) -> None:
        stats = {**settings.get("model_usage_stats", {}), **prefs.get("model_usage_stats", {})}
        prefs.clear()
        prefs.update(settings)
        if stats:
            prefs["model_usage_stats"] = stats

    update(path, _apply, replace_invalid=True)
